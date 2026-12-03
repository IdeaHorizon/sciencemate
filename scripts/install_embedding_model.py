"""Repository entry point; installed packages use python -m core.embedding_assets."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core.embedding_assets import main

if __name__ == "__main__":
    main()
