# Prompt: make Flights of Fantasy as fast as it can be on phones, without changing how it looks

Paste everything below the line into a new session on the `flightsim2026` repo
(or `FlightSim2026-phone` if the phone build lives there).

---

You are working on **Flights of Fantasy**, a Unity 6 flight and space simulator
whose rule is **derive, don't tune**. Your job is to find every honest
millisecond that can be taken off a phone frame, **without making the game look
worse on any device**. The sneaky ones count most: the per-frame allocation, the
hidden GPU stall, the system that updates 60 times a second when 10 would be
invisible.

## Before you touch anything

1. Read `CLAUDE.md` in full and follow its rules. Pull the latest master first.
2. Run the headless suite (`dotnet test Tools/SimCoreTests/SimCoreTests.csproj`)
   and note what passes.
3. **Measure before you fix.** No change goes in on a hunch. For each candidate,
   record the cost before and after, in milliseconds per frame (CPU main thread,
   render thread, GPU) or bytes allocated per frame. If you can't measure it in
   this environment, say so plainly and mark the fix **unmeasured**.
4. Every item below is a **claim to check, not a fact**. Open the code, confirm
   the cost, and say so if a claim is wrong.

## The rule that matters most: no visual regressions

- A fix is allowed to change pixels only if the change is below what a player
  can see on **every** supported device. If you can't show that, it must not
  ship as the default.
- Anything that does cost looks (lower render scale, fewer shadow cascades,
  shorter draw distance) goes behind a **quality tier chosen per device class**,
  and the top tier must look exactly as it does today.
- Build a **visual parity check** first: fixed camera positions, fixed time of
  day and weather, same seed, screenshot before and after, and a pixel-diff with
  a stated threshold (a choice, labelled as one). Cover at least the runway at
  dawn, a cloud layer, the night sky, terrain at altitude, the cockpit HUD, and
  orbit. Run it for every fix that touches rendering.
- Test on at least three device classes: an old low-end Android (Mali-G52 or
  Adreno 610 class), a mid-range phone, and a recent iPhone or flagship. Say
  which you actually tested; do not claim a device you didn't.

## Where to look (ranked by how often it hides)

### 1. Per-frame garbage and allocations (CPU spikes from the GC)

- `new GUIStyle`, `new MaterialPropertyBlock`, `new` arrays or lists inside
  `Update`, `OnGUI`, `LateUpdate` or any per-marker loop. Cache and reuse.
- String building every frame: log lines, HUD text, `string.Format`,
  concatenation. Format only when the value changes, or into a reused
  `StringBuilder`. Logs that build a string and then dedupe it still paid for the
  string.
- LINQ, closures and lambdas in hot paths, boxing, `foreach` over non-generic
  collections, `params` calls.
- `GetComponent`, `Find`, `Camera.main`, `FindObjectsOfType` outside `Awake` or
  `Start`.
- Use the Memory Profiler or the Profiler's GC Alloc column. The target is **zero
  bytes per frame in steady flight**. Report the before and after.

### 2. GPU and CPU stalls (the ones that look like random hitches)

- Synchronous `ReadPixels`, `GetPixel`, `GetData` or `Texture2D.Apply` on the
  render path. Replace with `AsyncGPUReadback` and accept a frame or two of
  latency where it is invisible (for example, sky colour sampling).
- Anything that waits for the GPU: `Camera.Render` in the loop, `RenderTexture`
  readbacks, `Physics.SyncTransforms`, `Canvas.ForceUpdateCanvases`.
- Shader variant compilation at first use. Prewarm with a
  `ShaderVariantCollection` during loading, and strip variants that can never
  occur so builds and load times shrink.

### 3. Update rates that are higher than anyone can see

- List every system that runs each frame, and for each ask what rate it needs.
  Candidates: sky, night sky, weather, cloud layer, place and surface markers,
  terrain streaming decisions, journey and map overlays, minimap, audio
  occlusion, AI traffic.
- Move slow-changing systems to a lower tick (every 2nd to 10th frame, or a fixed
  rate) and **interpolate** anything the player can see move. A staggered
  scheduler spreads the work so no frame gets all of it.
- Many separate `MonoBehaviour.Update` calls cost more than one manager that
  loops over a plain array. Measure it before changing it.

### 4. Rendering cost that doesn't show

- **SRP Batcher breakers.** A `MaterialPropertyBlock` on a renderer breaks SRP
  batching for it. Check markers, labels and clouds, and use per-material
  properties or GPU instancing instead.
- **Overdraw and fill rate**, the usual phone bottleneck: stacked transparent
  clouds, sky domes, particle layers, full-screen effects. Shrink quads to what
  is visible, cull what is behind opaque geometry, and drop hidden passes.
- **Passes nobody reads.** Turn off the depth texture, opaque texture, HDR, SSAO
  or post-processing wherever nothing samples them. Check the URP asset per
  quality level.
- **Shadows:** cascade count, distance, resolution, and whether small or distant
  casters are being drawn into the map. Often the cheapest large win.
- **MSAA against the render scale.** Check what is really on per device class,
  and whether UI is rendered at the 3D resolution.
- **Dynamic resolution** (or `OnDemandRendering`) for menus, pause pages and
  other static screens. A paused game should draw almost nothing.
- **Textures and meshes:** ASTC on Android, a sensible block size, mipmaps on,
  Read/Write off, streaming mipmaps on, and no uncompressed UI atlases.
  Terrain: mesh LOD, pooled mesh buffers, and no rebuilding rings that did not
  move.
- **Draw calls and state changes:** static and dynamic batching, instancing for
  trees, rocks and buildings, and a texture atlas for markers.

### 5. Physics and the simulation step

- Fixed timestep: is the flight model stepped more often than it needs to be? Is
  there more than one substep per frame on a slow frame (the "spiral of death")?
  Cap it.
- Physics layers and the collision matrix. Disable `autoSyncTransforms`.
- Anything in `SimCore` that is pure maths and runs hot is a candidate for
  Burst or jobs. **SimCore must stay free of `UnityEngine`**: if you move work
  to jobs, keep the pure function in SimCore and call it from the Game side.

### 6. UI

- Canvas rebuilds: put static and dynamic elements on separate canvases, switch
  off `Raycast Target` on non-interactive graphics, avoid layout groups on
  anything that updates, and don't change text every frame if the value didn't
  change.
- UI Toolkit surfaces: avoid per-frame style changes, and use
  `usage-hints` on elements that move.

### 7. Load time and memory

- Anything built on the main thread at start (land-cover textures, globe maps,
  `GlobalDem.Load`). Move to async or a background thread, or pre-bake it.
- Managed stripping, IL2CPP, ARM64, incremental GC, and Vulkan or GLES3 per
  device. Check the build settings are what you think they are.
- `Debug.Log` in release builds costs real time: strip it with a conditional.
- Memory: peak and steady-state on the lowest device, because the OS kills a
  phone app long before it runs out of frame time.

### 8. Heat and battery (sustained speed beats peak speed)

- A phone that throttles after five minutes is slower than one that runs a bit
  lower all the time. Measure sustained frame time over 10 or more minutes, not
  the first 30 seconds.
- Use `Application.targetFrameRate` deliberately (30 or 60, or 120 where it
  matters), set `vSyncCount` accordingly, and consider the Adaptive Performance
  package for thermal state.

## How to work

- **SimCore stays free of `UnityEngine`.** A decision (for example "what update
  rate does this system need", "what quality tier is this device") belongs in
  SimCore as a pure, tested function. `Game` only reads state and acts on it.
- **Every number is cited or labelled a choice** in the source next to it: the
  tick rates, the thresholds, the tier cut-offs.
- **After any change to `Game` or `Editor`**, run `./Tools/check-unity-build.sh`
  if you are on a Mac with Unity. If you can't, say so plainly in the commit
  message and the summary: the Game code has not been compiled by Unity.
- **One commit per fix**, with a message that says what was wrong, what it cost
  (ms or bytes per frame), and what you measured after. Fetch and merge
  `origin/master` before pushing; never reset or force-push.
- When you change behaviour a player can see, update `Docs/Manual.md` and rerun
  `python3 Tools/BuildManual/build-manual.py`.
- **Stop and ask me** before any change that alters how the game looks or feels
  in a way a player could notice, and tell me what they would notice.

## What I want back

1. **A ranked table**: fix, where, ms or bytes saved per frame, device class
   measured on, visual risk (none, below threshold, or tier-gated), and whether
   it is measured or estimated.
2. **A list of what you could not measure here** and exactly how I can: which
   build, which device, which Profiler view, and what to press.
3. **The false claims**: anything above that turned out not to be a problem.
4. **A ranked list of what to do next**, with the biggest remaining cost first.
5. A short summary of the visual parity results: which scenes, what threshold,
   and the largest difference found.
