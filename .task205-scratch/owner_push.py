# Fixture: an application module that ESTABLISHES ownership by pushing its own
# Bottle onto the global AppStack and never pops it (claim stays for process life).
import bottle

app = bottle.Bottle()
app.label = 'OWNER-PUSH'
bottle.default_app.push(app)  # stack head becomes this app, permanently


@bottle.route('/owner')
def owner_route():
    return 'owner'
