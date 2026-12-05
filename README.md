<img src="docs/icon.svg" alt="Render Timelapse icon" width="128" align="right">

# Render Timelapse

Blender add-on that records your modelling process and renders it as a
timelapse video. Instead of screen-recording the Blender UI, it stores the
scene states and viewport movements while you work and later renders them as
a clean animation.

Demo video (5 min):

https://github.com/user-attachments/assets/2d3594e8-60fe-4f70-8205-70198636617d

## Features

- Records mesh edits, sculpting, modifiers and Geometry Nodes, materials and
  textures, transforms, lights, World background and viewport navigation.
- Follows Blender's undo history, so undone work is left out of the video.
- Renders in a separate background Blender process with interpolated camera
  movement and animated transitions between states.
- History panel to browse, preview and restore recorded states, including
  undone branches.

## Requirements

Blender 5.1 or newer. No additional Python packages are needed.

## Installation

Build the extension:

```bash
blender --command extension build --source-dir render_timelapse --output-dir dist
```

In Blender, open `Edit > Preferences > Get Extensions`, choose
`Install from Disk...` in the menu in the top right and select
`dist/render_timelapse-0.1.0.zip`.

For development, add this repository as a local extension repository instead
(`Get Extensions > Repositories > + > Add Local Repository`).

## Usage

The panels are in the 3D Viewport sidebar (`N`) under "Render Timelapse".

1. **Recording:** choose an output directory, press "Start Recording", model as
   usual and press "Stop Recording".
2. **Rendering:** the finished recording is loaded automatically. Adjust
   camera, timing and render settings and press "Render Timelapse".
3. **History:** browse and preview the recorded states, restore one or switch
   between undo branches.

A recording consists of a compressed main file and folders for meshes,
materials, assets and previews, so keep them together when moving a
recording. The format is described in
[JSON_TEMPLATE.jsonc](docs/export-template/JSON_TEMPLATE.jsonc).

## Limitations

- Animation keyframes, simulations, Grease Pencil, volumes, point clouds and
  collection hierarchy are not replayed.
- Very large recordings load all mesh states before rendering.
- Dyntopo and Multires sculpting is not tested in long sessions yet.

Open tasks are in [TODO.md](TODO.md), the development blog is
[BLOG.md](BLOG.md) and the presentation slides are in [slides](slides).

## Development

```bash
pip install -r requirements.txt
pytest -q
for t in tests/blender_*.py; do
  blender --background --factory-startup --python-exit-code 1 --python "$t" || break
done
```

## License

GPL-3.0-or-later, see [LICENSE](LICENSE). Third-party assets in `slides/` and
`video/` have their own licenses, see the README files next to them.
