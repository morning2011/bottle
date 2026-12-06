"""Cleanup-boundary checks: what removes an app from the default stack,
and what does NOT (Bottle.close/reset only touch the app itself)."""
import bottle

st = bottle.default_app
print('initial depth:', len(st))

# Simulate the test harness (test/tools.py ServerTestBase): push per-test app,
# decorate through module shortcut, then unconditional pop in tearDown.
g = bottle.default_app()          # lazily materialize the shared bottom app G
print('after lazy lookup depth:', len(st), 'G id=%#x' % id(g))

t = bottle.app.push()             # setUp: fresh per-test Bottle on top
t.label = 'TEST-T'
@bottle.route('/in-test')         # decorator resolves stack head -> t
def f():
    return 'x'
print('during test: head=%r routes(head)=%s' % (t.label, [r.rule for r in t.routes]))
print('  G still has routes:', [r.rule for r in g.routes], '| stack depth:', len(st))

popped = bottle.app.pop()         # tearDown: unconditional list.pop()
print('tearDown pop returned same t?', popped is t, '| depth after pop:', len(st))
print('  default lookup now -> G?', bottle.default_app() is g)

# Context-manager boundary is identity-agnostic: __exit__ pops the current top.
a, b = bottle.Bottle(), bottle.Bottle()
with a:
    with b:
        print('nested with: head is b?', bottle.default_app() is b, 'depth', len(st))
    print('after inner exit: head is a?', bottle.default_app() is a)
print('after outer exit: depth', len(st), '(back to G)')

# Bottle.close() closes plugins but must NOT detach the app from the stack.
c = bottle.Bottle()
st.push(c)
print('before close: c in stack?', c in st)
c.close()
print('after Bottle.close(): c still in stack?', c in st, '| head is c?', st[-1] is c)

# list.clear() is the only bulk reset; no Bottle API resets the global stack.
st.clear()
print('after AppStack.clear(): depth', len(st), '| next lookup creates new app:',
      bottle.default_app() is not c)
