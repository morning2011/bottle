"""Clean sequence trace: never call the stack during imports (so lazy creation
is driven only by the fixture modules' own decorators). Only at the end do we
perform the default lookup, exactly like `run(app=None)` would."""
import sys
import importlib
import bottle

order = sys.argv[1].split(',')
print('ORDER:', order)
st = bottle.default_app
print('  boot: stack len=%d (bottle imported, no app created yet)' % len(st))
for name in order:
    importlib.import_module(name)
    if st:
        head = st[-1]
        print('  after %-12s len=%d head=%#x label=%r head_routes=%s'
              % (name, len(st), id(head), getattr(head, 'label', '-'),
                 sorted(r.rule for r in head.routes)))
    else:
        print('  after %-12s len=0 (stack empty; module used no shortcut that'
              ' materialized a default)' % name)
print('  --- import phase finished; now ONE default lookup (run()-style) ---')
cur = st()
print('  default lookup -> %#x label=%r routes=%s'
      % (id(cur), getattr(cur, 'label', '-'), sorted(r.rule for r in cur.routes)))
print('  full stack ownership map:')
for i, a in enumerate(st):
    print('    [%d] %#x %-12r %s' % (i, id(a), getattr(a, 'label', '-'),
                                     sorted(r.rule for r in a.routes)))
