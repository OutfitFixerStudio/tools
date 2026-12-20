# formats: Glacier 2 (HITMAN 3) resource readers / writers

| file | what |
|---|---|
| `primfast.py` | numpy fast path for [io_scene_glacier](https://github.com/glacier-modding/io_scene_glacier)'s PRIM (mesh) vertex buffers. Same objects, same values, same bytes as the add-on's reader / writer (`verify` / `verify2` prove it on real files), ~10-50x faster. v2 keeps vertex blocks as numpy columns until something touches `.vertices`. Needs numpy and io_scene_glacier (BSD-3, not included) on `sys.path`. Its `_WRAPS` section accelerates our own pipeline helpers and is inert without them |
| `temp.py` | readers for TEMP (entity templates) and TBLU (template blueprints): BIN1 container, type table, properties, sub-entities, pins, aliases. Optional name sources: `GLACIER_INCLUDE` (SDK header dirs, for `m_*` property names), `TEMP_IDENTS` (identifier list) |

No game data is included.
