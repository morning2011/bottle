# Fixture: plain module-level shortcut route (no explicit Bottle).
import bottle


@bottle.route('/b')
def route_b():
    return 'b'
