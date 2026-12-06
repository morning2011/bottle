# Fixture for bottle.load_app(): plain module-level shortcuts only.
import bottle


@bottle.route('/lp')
def load_plain_route():
    return 'load-plain'
