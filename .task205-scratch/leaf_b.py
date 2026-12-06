# Fixture: a route module that only uses module-level shortcuts.
import bottle


@bottle.route('/leaf-b')
def leaf_b_route():
    return 'leaf-b'
