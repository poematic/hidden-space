# Usage (from TRM repo):
# python dataset/build_small_sudoku_dataset.py 
#   --n 9 
#   --source-repo <path to hugging face autor and dataset, e.g. sapientinc/sudoku-extreme>
#   --output-dir data/<chosen data folder name (withouth specifications)> 
#   --subsample-size 1000 
#   --num-aug 1000
#   --percent 10 # At maximum 50%

import os
import json
import csv
import numpy as np
import math
import shutil

from typing import Optional
from argdantic import ArgParser
from pydantic import BaseModel
from huggingface_hub import hf_hub_download
from tqdm import tqdm

from common import PuzzleDatasetMetadata

N: int = None
cli = ArgParser()


class DataProcessConfig(BaseModel):
    percent: float  # Percentage of the original test split (e.g. 10 = 10%)
    n: int = 9
    source_repo: Optional[str] = None
    output_dir: Optional[str] = None
    subsample_size: Optional[int] = None
    min_difficulty: Optional[int] = None
    num_aug: int = 0


def shuffle_sudoku(board: np.ndarray, solution: np.ndarray): # Does not check for duplicates
    num_cells = N * N
    num_bands = math.isqrt(N)
    
    # Create a random digit mapping: a permutation of [0, 1, 2, ..., N], with zero (blank) unchanged
    digit_map = np.pad(np.random.permutation(np.arange(1, N + 1)), (1, 0))
    
    # Randomly decide whether to transpose.
    transpose_flag = np.random.rand() < 0.5

    # Generate a valid row permutation:
    # - Shuffle the num_bands bands (each band = num_bands rows) and for each band, shuffle its num_bands rows.
    bands = np.random.permutation(num_bands)
    row_perm = np.concatenate([b * num_bands + np.random.permutation(num_bands) for b in bands])

    # Similarly for columns (stacks).
    stacks = np.random.permutation(num_bands)
    col_perm = np.concatenate([s * num_bands + np.random.permutation(num_bands) for s in stacks])

    # Build an num_cells->num_cells mapping. For each new cell at (i, j)
    # (row index = i // N, col index = i % N),
    # its value comes from old row = row_perm[i//N] and old col = col_perm[i%N].
    mapping = np.array([row_perm[i // N] * N + col_perm[i % N] for i in range(num_cells)])

    def apply_transformation(x: np.ndarray) -> np.ndarray:
        # Apply transpose flag
        if transpose_flag:
            x = x.T
        # Apply the position mapping.
        new_board = x.flatten()[mapping].reshape(N, N).copy()
        # Apply digit mapping
        return digit_map[new_board]

    return apply_transformation(board), apply_transformation(solution)


def sample_test_rows(rows, config: DataProcessConfig):
    # The target size is relative to the original, unfiltered test split.
    target_size = round(len(rows) * config.percent / 100)
    eligible = [row for row in rows
                if config.min_difficulty is None or int(row[3]) >= config.min_difficulty]
    if not 5 <= target_size <= len(eligible):
        raise ValueError("Requested test size must be at least five and fit the available test puzzles.")

    ratings = np.array([int(row[3]) for row in eligible])
    cutoffs = np.quantile(ratings, [0.2, 0.4, 0.6, 0.8])
    # Keep identical ratings together: cutoff values belong to the lower group.
    group_ids = np.searchsorted(cutoffs, ratings, side="left")
    groups = [np.flatnonzero(group_ids == i) for i in range(5)]
    capacities = np.array([len(group) for group in groups])
    if np.any(capacities == 0):
        raise ValueError("Cannot create five nonempty quintile groups without splitting identical ratings.")

    # Distribute samples equally across quintiles, differing by at most one.
    quotas = np.full(5, target_size // 5, dtype=int)
    quotas[:target_size % 5] += 1
    if np.any(quotas > capacities):
        raise ValueError("Not enough puzzles in a quintile for the requested sample size.")

    # Independent RNG: does not change training subsampling or augmentation.
    rng = np.random.default_rng(42)
    selected = np.concatenate([
        rng.choice(group, size=int(quota), replace=False)
        for group, quota in zip(groups, quotas)
    ])
    rng.shuffle(selected)  # Mix difficulty groups across test batches.

    print(f"Test subset: {target_size}/{len(rows)} puzzles ({config.percent:g}%)")
    for i, (group, quota) in enumerate(zip(groups, quotas), start=1):
        print(f"Quintile {i}: rating {ratings[group].min()}-{ratings[group].max()}, "
              f"{quota}/{len(group)} puzzles")

    return [eligible[i] for i in selected]


def convert_subset(set_name: str, config: DataProcessConfig):
    num_cells = N * N
    
    inputs = []
    labels = []
    
    # Read CSV
    with open(hf_hub_download(config.source_repo, f"{set_name}.csv", repo_type="dataset"), newline="") as csvfile:
        reader = csv.reader(csvfile)
        header = next(reader)
        if set_name == "test":
            reader = sample_test_rows(list(reader), config)
            # The test CSV must contain exactly the rows used to build the arrays.
            with open(f"{set_name}_data.csv", "w", newline="") as output_file:
                writer = csv.writer(output_file)
                writer.writerow(header)
                writer.writerows(reader)
        else:
            shutil.copy(csvfile.name, f"{set_name}_data.csv")
        for _, question, answer, rating in reader:
            if (config.min_difficulty is None) or (int(rating) >= config.min_difficulty):
                assert len(question) == num_cells and len(answer) == num_cells

                inputs.append(np.frombuffer(question.replace('.', '0').encode(), dtype=np.uint8).reshape(N, N) - ord('0'))
                labels.append(np.frombuffer(answer.encode(), dtype=np.uint8).reshape(N, N) - ord('0'))

    # If subsample_size is specified for the training set,
    # randomly sample the desired number of examples.
    if set_name == "train" and config.subsample_size is not None:
        total_samples = len(inputs)
        if config.subsample_size < total_samples:
            indices = np.random.choice(total_samples, size=config.subsample_size, replace=False)
            inputs = [inputs[i] for i in indices]
            labels = [labels[i] for i in indices]

    # Generate dataset
    num_augments = config.num_aug if set_name == "train" else 0

    results = {k: [] for k in ["inputs", "labels", "puzzle_identifiers", "puzzle_indices", "group_indices"]}
    puzzle_id = 0
    example_id = 0
    
    results["puzzle_indices"].append(0)
    results["group_indices"].append(0)
    
    for orig_inp, orig_out in zip(tqdm(inputs), labels):
        for aug_idx in range(1 + num_augments):
            # First index is not augmented
            if aug_idx == 0:
                inp, out = orig_inp, orig_out
            else:
                inp, out = shuffle_sudoku(orig_inp, orig_out)

            # Push puzzle (only single example)
            results["inputs"].append(inp)
            results["labels"].append(out)
            example_id += 1
            puzzle_id += 1
            
            results["puzzle_indices"].append(example_id)
            results["puzzle_identifiers"].append(0)
            
        # Push group
        results["group_indices"].append(puzzle_id)
        
    # To Numpy
    def _seq_to_numpy(seq):
        arr = np.concatenate(seq).reshape(len(seq), -1)
        
        assert np.all((arr >= 0) & (arr <= N))
        return arr + 1
    
    results = {
        "inputs": _seq_to_numpy(results["inputs"]),
        "labels": _seq_to_numpy(results["labels"]),
        
        "group_indices": np.array(results["group_indices"], dtype=np.int32),
        "puzzle_indices": np.array(results["puzzle_indices"], dtype=np.int32),
        "puzzle_identifiers": np.array(results["puzzle_identifiers"], dtype=np.int32),
    }

    # Metadata
    metadata = PuzzleDatasetMetadata(
        seq_len=num_cells,
        vocab_size=1 + 1 + N,  # PAD + "0" ... "N"
        pad_id=0,
        ignore_label_id=0,
        blank_identifier_id=0,
        num_puzzle_identifiers=1,
        total_groups=len(results["group_indices"]) - 1,
        mean_puzzle_examples=1,
        total_puzzles=len(results["puzzle_indices"]) - 1, 
        sets=["all"]
    )

    # Save metadata as JSON.
    save_dir = os.path.join(config.output_dir, set_name)
    os.makedirs(save_dir, exist_ok=True)
    
    shutil.move(f"{set_name}_data.csv", f"{config.output_dir}/{set_name}/{set_name}_data.csv")
    
    with open(os.path.join(save_dir, "dataset.json"), "w") as f:
        json.dump(metadata.model_dump(), f)
        
    # Save data
    for k, v in results.items():
        np.save(os.path.join(save_dir, f"all__{k}.npy"), v)
        
    # Save IDs mapping (for visualization only)
    with open(os.path.join(config.output_dir, "identifiers.json"), "w") as f:
        json.dump(["<blank>"], f)


@cli.command(singleton=True)
def preprocess_data(config: DataProcessConfig):
    global N
    N = config.n
    if not 0 < config.percent <= 50:
        raise ValueError("percent must be in (0, 50].")
    if N != 9:
        raise ValueError("Quintile-based sampling requires the 9x9 rating dataset.")
    
    source_repo = "sapientinc/sudoku-extreme"
    output_dir = "data/sudoku-extreme"

    config.source_repo = config.source_repo or source_repo
    config.output_dir = config.output_dir or output_dir

    sample_size = "full" if config.subsample_size is None else config.subsample_size
    min_difficulty = "all" if config.min_difficulty is None else config.min_difficulty
    config.output_dir = f"{config.output_dir}-ss-{sample_size}-diff-{min_difficulty}-augs-{config.num_aug}-test-{config.percent:g}pct"

    convert_subset("train", config)
    convert_subset("test", config)


if __name__ == "__main__":
    cli()
