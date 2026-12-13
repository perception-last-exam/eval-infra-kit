import bpy, time
t0 = time.time()
s = bpy.context.scene; s.render.engine = 'CYCLES'
p = bpy.context.preferences.addons['cycles'].preferences
for kind in ('OPTIX', 'CUDA'):
    p.compute_device_type = kind; p.get_devices()
    for d in p.devices: d.use = d.type == kind
    s.cycles.device = 'GPU'; s.cycles.samples = 16; s.render.resolution_x = 320; s.render.resolution_y = 240
    s.render.filepath = f'/work/output/probe_{kind}.png'
    t = time.time(); bpy.ops.render.render(write_still=True)
    print('RENDER_DONE', kind, [d.name for d in p.devices if d.use], round(time.time() - t, 1), 's')
print('TOTAL', round(time.time() - t0, 1), 's')
