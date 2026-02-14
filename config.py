"""
FILENAME: config.py
FILE PIPELINE:
- INPUTS: imported by main.py
- OUTPUTS: sampling parameters used in main.py when calling the VLM

NOTES:
- Keep these values stable for deterministic tool syntax.
"""

TEMPERATURE: float = 0.3
TOP_P: float = 0.95
MAX_TOKENS: int = 300
