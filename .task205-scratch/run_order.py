"""Reproduce import-order sensitivity of bottle's default-app ownership.

Usage:
    python run_order.py mod1,mod2,... [wsgi-path,wsgi-path,...]

Prints the AppStack state after every import and the post-import lookup result,
plus optional WSGI probes against the app that `run()` would resolve to.
"""
import sys
import importlib
from wsgiref.util import setup_testing_defaults

import bottle

REPO = '/srv/fb2/morning2011/0205-bottle-1-d5a8b62a'


def rules_of(app):
    return sorted(getattr(r, 'rule', '?') for r in getattr(app, 'routes', []))


def snap(label, do_lookup=True):
    st = bottle.default_app  # the AppStack object itself (NOT called)
    print('  [%s] stack_depth=%d  aliases_identical=%s'
          % (label, len(st), bottle.app is bottle.default_app is bottle.apps))
    for i, a in enumerate(st):
        print('    stack[%d] id=%#014x label=%-12r routes=%s'
              % (i, id(a), getattr(a, 'label', '-'), rules_of(a)))
    if do_lookup:
        cur = bottle.default_app()  # AppStack.__call__ -> head, lazy-creates if empty
        print('    >> default lookup bottle.default_app() -> id=%#014x label=%r routes=%s'
              % (id(cur), getattr(cur, 'label', '-'), rules_of(cur)))
    return st


def wsgi_probe(app, path):
    env = {}
    setup_testing_defaults(env)
    env['PATH_INFO'] = path
    captured = {}

    def start_response(status, headers, exc_info=None):
        captured['status'] = status

    body = app(env, start_response)
    try:
        data = b''.join(body)
    finally:
        if hasattr(body, 'close'):
            body.close()
    print('    WSGI GET %-10s -> %s body=%r' % (path, captured.get('status'), data[:40]))


def main():
    order = sys.argv[1].split(',') if len(sys.argv) > 1 and sys.argv[1] else []
    probes = sys.argv[2].split(',') if len(sys.argv) > 2 and sys.argv[2] else []
    print('bottle file : %s' % bottle.__file__)
    print('bottle ver  : %s' % bottle.__version__)
    print('IMPORT ORDER: %s' % order)
    snap('process start', do_lookup=False)
    for name in order:
        print('--- import %s ---' % name)
        importlib.import_module(name)
        snap('after import %s' % name)
    print('=== IMPORTS COMPLETE ===')
    st = snap('final')
    resolved = None or bottle.default_app()  # mirrors run(): app = app or default_app()
    print('run()-style resolution (app=None) -> id=%#014x label=%r'
          % (id(resolved), getattr(resolved, 'label', '-')))
    for path in probes:
        wsgi_probe(resolved, path)


if __name__ == '__main__':
    main()
