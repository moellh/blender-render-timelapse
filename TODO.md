# Tasks

This list contains only remaining work. Implemented behavior is described in
`README.md` and covered by the regression suites.

## MVP

### Recording and replay

- [ ] Validate Dyntopo capture interactively across a longer sculpting session
- [ ] Add exact UDIM/sequence/movie asset bundling (ordinary and packed images work)

### Timelapse rendering

- [ ] Record viewport projection extents for exact orthographic framing
- [ ] Track and replay authored Blender animation/keyframe data

## Performance and resilience

- [ ] Roll very large/hour-long recordings into linked parts at a configured limit
- [ ] Stream/chunk mesh sidecars rather than loading every version at once
- [ ] Lazily pre-bake a bounded window of render states for very large histories
- [ ] Add a large-scene/Sponza soak benchmark with callback-latency and memory budgets

## Broader format support

- [ ] Workflow/operator analysis beyond visible dependency-graph results
- [ ] Collection hierarchy and collection visibility animation
- [ ] Grease Pencil
- [ ] Armature and lattice deformation source data
- [ ] Volume, point-cloud, particle, and simulation-specific replay
