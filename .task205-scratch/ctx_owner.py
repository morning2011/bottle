# Fixture: the documented 0.13 pattern - a module-owned Bottle is pushed via a
# `with` block; route modules imported INSIDE the block bind to this app.
# The block exits at module import end, so the stack pop is balanced.
import bottle

app = bottle.Bottle()
app.label = 'CTX-OWNER'

with app:
    import leaf_a  # noqa: F401  (first import executes its @bottle.route here)

    @bottle.route('/ctx')
    def ctx_route():
        return 'ctx'
