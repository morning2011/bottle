# Fixture: a route module that only uses module-level shortcuts.
import bottle


@bottle.route('/leaf-a')
def leaf_a_route():
    return 'leaf-a'
