"""Exercise bottle.load_app() ownership isolation and cleanup boundary."""
import bottle

print('bottle:', bottle.__file__)
print('stack before load_app: depth=%d' % len(bottle.default_app))

rv = bottle.load_app('load_plain')
print('load_app("load_plain") returned: %r callable=%s' % (rv, callable(rv)))
print('  returned app routes:', sorted(r.rule for r in rv.routes))
print('stack after load_app (finally removed tmp): depth=%d' % len(bottle.default_app))
for i, a in enumerate(bottle.default_app):
    print('  stack[%d] %#x %s' % (i, id(a), sorted(r.rule for r in a.routes)))

rv2 = bottle.load_app('load_named:app')
print('load_app("load_named:app") returned module app: %r label=%r'
      % (rv2, getattr(rv2, 'label', '-')))
print('  routes:', sorted(r.rule for r in rv2.routes))
print('stack after second load_app: depth=%d' % len(bottle.default_app))

cur = bottle.default_app()
print('subsequent default lookup lazily creates fresh app: %#x routes=%s'
      % (id(cur), sorted(r.rule for r in cur.routes)))
