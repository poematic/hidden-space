"""
Function:
Solves a 4x4 or 9x9 Sudoku puzzle using a trained TRM model.

Usage:
python solve_sudoku.py <sudoku digit sequence (0 or . for empty cells)> \
--config checkpoints/<data_path>/<run_name>/all_config.yaml \
--checkpoint checkpoints/<data_path>/<run_name>/step_<step_number>
"""

import argparse
import json
import yaml
import torch

from pathlib import Path
from utils.functions import load_model_class


def parse_puzzle(text: str, size: int) -> list[int]:
    cells = ["0" if c == "." else c for c in text if c not in " \t\r\n|,+-"]
    if len(cells) != size**2:
        raise ValueError(f"Expected {size**2} cells for a {size}x{size} Sudoku; got {len(cells)}.")
    if any(c not in "0123456789"[:size + 1] for c in cells):
        raise ValueError(f"Use digits 1–{size}, with 0 or . for blank cells.")
    return [int(c) for c in cells]


def load_state_dict(path: Path, device: torch.device) -> dict:
    try:
        state = torch.load(path, map_location=device, weights_only=True)
    except TypeError:  # Older PyTorch versions
        state = torch.load(path, map_location=device)
    if isinstance(state, dict) and "state_dict" in state and isinstance(state["state_dict"], dict):
        state = state["state_dict"]
    if not isinstance(state, dict):
        raise TypeError(f"Checkpoint at {path} does not contain a state dictionary.")
    # Training may have saved a torch.compile() wrapper, whose keys have this prefix.
    if state and all(key.startswith("_orig_mod.") for key in state):
        state = {key.removeprefix("_orig_mod."): value for key, value in state.items()}
    return state


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("puzzle")
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--checkpoint", type=Path, required=True)
    args = parser.parse_args()

    config = yaml.safe_load(args.config.read_text(encoding="utf-8"))
    data_path = Path(config["data_paths"][0])
    checkpoint = args.checkpoint or Path(config["checkpoint_path"])

    metadata_path = data_path / "train" / "dataset.json"
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    seq_len = metadata["seq_len"]
    size = {16: 4, 81: 9}.get(seq_len)
    if size is None:
        raise ValueError(f"Expected seq_len 16 or 81, got {seq_len}.")
    raw_puzzle = parse_puzzle(args.puzzle, size)

    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    arch = config["arch"]
    model_cfg = {key: value for key, value in arch.items() if key not in {"name", "loss"}}
    model_cfg.update(
        batch_size=1,
        vocab_size=metadata["vocab_size"],
        seq_len=metadata["seq_len"],
        num_puzzle_identifiers=metadata["num_puzzle_identifiers"],
        causal=False,
    )
    loss_cfg = {key: value for key, value in arch["loss"].items() if key != "name"}

    model_cls = load_model_class(arch["name"])
    loss_head_cls = load_model_class(arch["loss"]["name"])
    
    model = model_cls(model_cfg)
    model = loss_head_cls(model, **loss_cfg).to(device)
    
    model.load_state_dict(load_state_dict(checkpoint, device), strict=True)
    model.eval()

    # Ordinary digits are shifted only inside the wrapper: blank 0 -> token 1,
    # digit 1 -> token 2, ..., digit 9 -> token 10. Label 0 is ignored at inference.
    batch = {
        "inputs": torch.tensor([[value + 1 for value in raw_puzzle]], dtype=torch.long, device=device),
        "labels": torch.full(
            (1, seq_len), metadata.get("ignore_label_id", 0), dtype=torch.long, device=device
        ),
        "puzzle_identifiers": torch.full(
            (1,), metadata.get("blank_identifier_id", 0), dtype=torch.long, device=device
        ),
    }

    with torch.inference_mode():
        with torch.device(device):
            carry = model.initial_carry(batch)

        all_finish = False
        while not all_finish:
            carry, _, _, predictions, all_finish = model(
                carry=carry, batch=batch, return_keys=["preds"]
            )

    token_ids = predictions["preds"][0].detach().cpu().tolist()
    # Decode TRM tokens back to ordinary Sudoku values. Token 0 is padding and
    # is shown as ? because it is not a Sudoku cell value.
    decoded = ["?" if token == 0 else str(token - 1) for token in token_ids]

    print(f"\nCheckpoint: {checkpoint}")
    print("Prediction:")
    for start in range(0, seq_len, size):
        print(" ".join(decoded[start : start + size]))
    print("Flat output:", "".join(decoded))
    if "?" in decoded:
        print("Note: ? means the model predicted the padding token, not a Sudoku symbol.")


if __name__ == "__main__":
    main()
