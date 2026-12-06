# Fixture for bottle.load_app('load_named:app'): explicit Bottle object.
import bottle

app = bottle.Bottle()
app.label = 'NAMED-APP'


@app.route('/ln')
def load_named_route():
    return 'load-named'
