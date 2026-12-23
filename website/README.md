# The Bay website

`scripts/build_docs_site.py` builds the site from this folder and from `docs/`:

    uv run python scripts/build_docs_site.py --out site

| Folder | What it holds |
|---|---|
| `templates/` | The pages, and in `templates/graphics/` the drawings |
| `content/` | The words and the data: comparison, plan examples, `shop.toml`, `flows.toml` |
| `icons/` | The Bay icon set, one file for each icon |
| `assets/` | Styles, scripts and fonts |

## The idea

A bay is the slot in the front of a server. An app is a caddy that slides into a free bay.
Every icon and every drawing uses that hardware.

## Colors have one meaning

| Color | Meaning |
|---|---|
| Orange | A part that moves, or a change on its way |
| Green | Running, healthy or allowed |
| Amber | Starting |
| Red | Refused or failed |

## Icons

- Draw on a grid of 32 by 32, straight from the front. No perspective, no thin outlines.
- Build the shape from solid parts, as if it came out of a case.
- Give each icon one orange part: the part that moves. Controls, such as search or close, have none.
- Do not write colors into the file. Use the classes below, and the page adds the colors.
- Set `--x` and `--y` on the orange group: the way the part moves when it unlatches.

| Class | Use |
|---|---|
| `p`, `s` | Solid shape, thick line |
| `l`, `w` | Shape or line in the back, lighter |
| `c`, `k` | Cut-out shape or line, in the color of the page |
| `h`, `hs` | The orange part, as a shape or a line |
| `hot`, `hot lit` | The group that moves, or that lights up |

In a template, write `{{ icon("box") }}`.

## Graphics

`templates/_parts.html` holds the parts: chassis, caddy, bay, module, cable, duct, laptop, browser.
Each graphic has a wide drawing and a small one for phones. Both use the same names.

`content/flows.toml` holds the stories. A story lights cables and changes parts by name.
The build stops when a story uses a name that is not in the drawing.

Motion needs a cause. A cable lights up, then the part at its end reacts. Hardware slides, stops
and latches. It does not fade. With reduced motion, each step shows its end state at once.
