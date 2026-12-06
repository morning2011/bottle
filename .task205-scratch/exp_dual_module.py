"""Show that default-app ownership is per imported bottle module object:
loading bottle.py a second time under a different name gives a second,
independent AppStack (the boundary the CLI shim at bottle.py _main tries
to preserve when running bottle.py directly as __main__)."""
import importlib.util

import bottle

REPO_BOTTLE = '/srv/fb2/morning2011/0205-bottle-1-d5a8b62a/bottle.py'
spec = importlib.util.spec_from_file_location('bottle_copy', REPO_BOTTLE)
bottle_copy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bottle_copy)

print('imported bottle      :', bottle.__file__, 'module id %#x' % id(bottle))
print('loaded bottle_copy   :', bottle_copy.__file__, 'module id %#x' % id(bottle_copy))
print('same module object?   :', bottle is bottle_copy)
print('same AppStack object? :', bottle.default_app is bottle_copy.default_app)

bottle_copy.route('/copy-only')(lambda: 'copy')
print('after decorating via bottle_copy:')
print('  bottle stack depth      =', len(bottle.default_app),
      'routes =', [r.rule for a in bottle.default_app for r in a.routes])
print('  bottle_copy stack depth =', len(bottle_copy.default_app),
      'routes =', [r.rule for a in bottle_copy.default_app for r in a.routes])
