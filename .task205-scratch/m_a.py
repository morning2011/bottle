# Fixture: plain module-level shortcut route (no explicit Bottle).
import bottle


@bottle.route('/a')
def route_a():
    return 'a'
