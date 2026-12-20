# ai-tree: HITMAN 3 compiled behaviour trees (AIBZ)

Tools to read, edit and test HITMAN 3's compiled NPC behaviour trees (AIBZ resources, BIN1 container) outside the
game. They are research quality and were written against game version 3.300.

| file | what |
|---|---|
| `aibz2.py` | exact AIBZ decoder / encoder: `decode` to JSON, `text` to a readable tree, `encode`, `roundtrip` (byte-exact) |
| `aibzpatch.py` | structural edits on a decoded tree (insert / replace nodes, re-thread links, rebuild relocations) |
| `bteval.py` | offline evaluator: runs a tree against a scenario (facts about entities / events) and prints the chosen branch |
| `aibb.py` | blackboard / reference listing helper |
| `reflect.py` | recovers Glacier 2 reflected types (IClassType / IEnumType property tables) statically from the exe into `data/types.json` (needed by aibz2) |
| `h3re.py`, `ana.py`, `xidx.py` | small static-analysis helpers for the exe (PE layout, functions, RTTI vtables, xrefs) |
| `run_scenarios.sh` | runs every scenario JSON in a folder through bteval |

## Setup

- Python 3.11+ with `numpy`, `capstone`, `pefile`.
- Your own copy of the game exe: `export H3_EXE=/path/to/HITMAN3.exe`.
- The enum names come from [ZHMTools](https://github.com/OrfeasZ/ZHMTools)' generated `ZHMGen.h`:
  `export ZHMGEN_H=/path/to/ZHMTools/Libraries/ResourceLib/Src/Generated/HM3/ZHMGen.h`.
- `python3 xidx.py`, then `python3 reflect.py build`. This writes `data/` (derived from your exe, not committed).
- AIBZ files: extract them from your game with any RPKG tool.

No game data is included.

## Format notes

- **BIN1 layout:** a 16-byte header (`BIN1`, version, big-endian data size), then the data, then segments. Segment
  `0x12EBA5ED` is the relocation list: every 8-byte pointer field, sorted.
- **Tree root:** a `BT_ConditionScope` plus `{pEnd, refsBegin, refsEnd}`.
- **Node types:** `BT_ConditionScope` (0), `BT_Random` (1), `BT_Match` (2), `BT_Sequence` (3). Types from 4 up are
  `SBehavior_*` / `SCondition_*` reflected structs.
- **`next` links:** each node's `next` is its pre-order successor after its subtree. The game's evaluator never
  backtracks.
- **Encoding:** aibz2 keeps every pointer symbolic (block + delta) and rebuilds links and relocations when it
  encodes. That is why inserted nodes work.
