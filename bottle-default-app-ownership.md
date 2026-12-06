# Bottle 默认应用归属分析：建立、查找与清理边界

> 分析对象：本仓库 `bottle.py`（版本 `0.14-dev`，单文件模块，commit `4bf4816`）
> 分析日期：2026-12-06
> 分析方法：源码走读 + 可复现实验（Python 3.12.3，直接导入仓库内 `bottle.py`）
> 配套实验脚本与夹具在分析过程中置于 `.task205-scratch/`（报告附录给出了完整复现方式）

---

## 0. 结论摘要（TL;DR）

1. **Bottle 没有一个固定的“全局默认应用单例”**。模块导入完成时，`bottle` 只建立一个**空的应用栈** `AppStack`，并把三个名字绑定到**同一个栈对象**：

   ```python
   # bottle.py:4538
   apps = app = default_app = AppStack()
   ```

   `bottle.app`、`bottle.default_app`、`bottle.apps` 是同一个 `list` 子类实例；`bottle.app()` / `bottle.default_app()` 是“调用这个栈”，返回**栈顶的 `Bottle` 实例**（栈空时惰性新建一个并压入栈底）。

2. **模块级装饰器（`@route`、`@get`、`@mount`、`@install` …）不在 `bottle` 导入时绑定应用**。它们是 `make_default_app_wrapper()` 生成的包装器，**每次被调用（即用户应用模块执行装饰的那一刻）才动态解析当前栈顶**：

   ```python
   # bottle.py:3118-3125
   def make_default_app_wrapper(name):
       @functools.wraps(getattr(Bottle, name))
       def wrapper(*a, **ka):
           return getattr(app(), name)(*a, **ka)   # app 是模块全局的 AppStack
       return wrapper
   ```

   因此，**一条路由归属哪个 `Bottle`，取决于该装饰语句执行瞬间栈顶是谁**——而模块导入顺序决定了“装饰语句首次执行时”栈的状态。

3. **“导入完成后默认查找结果如何变化”的精确回答**：导入阶段每执行一个模块级装饰，路由就按当时的栈顶落户；导入结束后栈本身不再变化，此后 `bottle.default_app()`（以及无参 `bottle.run()` 的解析，`bottle.py:3881`）固定返回**最终栈顶**。但最终栈顶不一定是承载最先导入模块路由的应用：
   - 若所有应用模块都只用模块级快捷装饰器、且没有任何显式 `push`/`with`，则第一个装饰调用惰性创建的共享应用 `G` 一直占据栈底兼栈顶，**调换纯模块的导入顺序不改变归属结构**（所有路由汇聚到同一个 `G`）。
   - 若存在“归属模块”在导入时把自己的 `Bottle` **永久 `push`** 到栈上（或通过 `with app:` 临时压栈），则导入顺序决定 `G`（惰性默认应用）与归属应用 `O/C` 谁在栈底、谁在栈顶：
     - 归属模块**先**导入并压栈：后续模块的路由全部汇入该归属应用，导入完成后默认查找返回它，全部路由可服务（实验 O1：`/owner`、`/leaf-a`、`/leaf-b` 均 200）。
     - 路由模块**先**导入：它们先触发惰性 `G` 并把路由挂在 `G`（栈底）；归属模块**后**导入并压入自己的 `O`（栈顶）。导入完成后默认查找返回 `O`，而 `/leaf-a`、`/leaf-b` 仍在被遮蔽的 `G` 上——无参 `run()` 服务 `O` 时这些路径 **404**（实验 O2：`/owner` 200，`/leaf-a`、`/leaf-b` 404）。
   - 若归属模块用的是文档推荐的 `with app:` 模式，则 `with` 块结束（通常就是该模块导入结束）时 `Bottle.__exit__` 执行 `default_app.pop()`，**归属应用被移出栈**；块内导入的子模块路由已经记在该应用上，但导入完成后的默认查找再也不会返回它（实验 C1/C2：`/ctx`、块内捕获的 `/leaf-a` 在终态默认应用上全部 404）。

4. **清理边界是纯栈操作，且与应用对象自身的生命周期解耦**：
   - 出栈原语只有继承自 `list` 的 `pop()`（无条件弹栈顶，`Bottle.__exit__` 与测试基类 `ServerTestBase.tearDown` 都用它）和 `remove(obj)`（按身份移除，`load_app` 的 `finally` 用它回收临时应用），以及没人在框架内部调用的 `clear()`。
   - `Bottle.close()`（只关插件，`bottle.py:815-818`）和 `Bottle.reset()`（重置路由缓存、触发 `app_reset`，`bottle.py:801-813`）**都不会把应用从默认栈移除**。
   - 框架自带的隔离导入 `bottle.load_app()`（`bottle.py:3805-3817`）用“压临时栈顶 → 导入 → `finally remove` + 恢复 `NORUN`”保证导入不污染当前默认栈；这是仓库内唯一显式划定“导入归属边界”的机制。
   - 默认栈是**每个 `bottle` 模块对象一份**的全局状态；同一进程把 `bottle.py` 以两个模块名加载（或直接运行 `bottle.py` 且缺少 `__main__` 别名垫片）会得到两个互不相干的栈（实验 dual）。CLI 在 `_main` 里用 `sys.modules.setdefault('bottle', sys.modules['__main__'])`（`bottle.py:4560-4561`）专门堵住 `python bottle.py` 直跑时的双栈问题。

---

## 1. 问题与分析范围

用户观察到的现象是：**应用模块的导入顺序变化时，模块级 `@route` 等快捷装饰器最终落到的“默认应用”不同**。本报告只回答三个边界问题：

- **建立**：默认应用（栈顶 `Bottle`）在什么时刻、由谁创建或压入？
- **查找**：模块级快捷装饰器与 `run()`/CLI 在什么时刻、按什么规则解析默认应用？请求处理时的 `request.app` 是否走同一套查找？
- **清理**：谁把应用移出默认栈？哪些“清理”其实与栈无关？导入顺序为什么能改变终态查找结果？

涉及的仓库代码：`bottle.py`（核心）、`test/tools.py`、`test/test_wsgi.py`、`test/test_importhook.py`、`docs/api.rst`、`docs/tutorial.rst`、`docs/changelog.rst`。未修改任何仓库源码；实验夹具全部放在临时目录，验证后可删除。

---

## 2. 数据模型：一个 `AppStack`，三个别名

### 2.1 栈对象在 `bottle` 模块初始化的最后建立

```python
# bottle.py:4533-4538
#: A thread-safe namespace. Not used by Bottle.
local = threading.local()

# Initialize app stack (create first empty Bottle app now deferred until needed)
# BC: 0.6.4 and needed for run()
apps = app = default_app = AppStack()
```

要点：

- `AppStack` 定义在 `bottle.py:2480-2500`，是 `list` 的子类：

  ```python
  class AppStack(list):
      """ A stack-like list. Calling it returns the head of the stack. """

      def __call__(self):
          """ Return the current default application. """
          return self.default

      def push(self, value=None):
          """ Add a new :class:`Bottle` instance to the stack """
          if not isinstance(value, Bottle):
              value = Bottle()
          self.append(value)
          return value
      new_app = push

      @property
      def default(self):
          try:
              return self[-1]
          except IndexError:
              return self.push()
  ```

- 赋值链式绑定使 `bottle.app is bottle.default_app is bottle.apps` 恒为 `True`（实验启动时打印 `aliases_identical=True`）。**历史命名 `default_app` 像一个“返回默认应用的函数”，但在当前代码里它就是栈本身**；调用 `bottle.default_app()` 走 `AppStack.__call__`。`docs/api.rst:19-22` 的描述（“Return the current default application. This is actually a callable instances of AppStack”）与之一致。`docs/changelog.rst:257` 记载 0.13 迁移说明中“`default_app` is obsolete. Use `app` instead”，但二者在本版本仍是同一对象的两个名字。
- 注释明确：**第一个 `Bottle` 被刻意延迟到需要时才创建**。导入 `bottle` 本身不会实例化任何 `Bottle`，栈长度为 0（实验 `boot: stack len=0`）。

### 2.2 路由的“归属”是路由对象上的固定引用

装饰器最终调用 `Bottle.route`（`bottle.py:843-892`），在 `decorator(callback)` 内为每个 rule/method 创建 `Route(self, ...)`（`bottle.py:885`），随后 `self.add_route(route)`（`bottle.py:889`）：

```python
# bottle.py:836-841
def add_route(self, route):
    """ Add a route object, but do not change the :data:`Route.app`
        attribute."""
    self.routes.append(route)
    self.router.add(route.rule, route.method, route, name=route.name)
```

`Route.__init__` 把所属应用固化下来（`bottle.py:472-494`）：

```python
def __init__(self, app, rule, method, callback, ...):
    #: The application this route is installed to.
    self.app = app
    ...
    self.config = app.config._make_overlay()
```

因此归属有两层含义，报告后文严格区分：

1. **注册期归属**：装饰执行时栈顶那个 `Bottle`——路由被追加到它的 `routes`/`router`，且 `Route.app` 指向它；
2. **服务期归属**：实际被 WSGI server 调用的那个 `Bottle` 实例（见 §4.2）。

`Bottle.merge()` 的文档（`bottle.py:764-768`）也佐证 `Route.app` 是不可变的归属记录：“The routes keep their 'owner', meaning that the `Route.app` attribute is not changed.”

---

## 3. 建立边界：默认应用从哪里来

默认应用的“建立”有四条路径，全部汇聚到同一个 `AppStack`。

### 3.1 路径一：惰性建立（最常见，也是导入顺序现象的根源）

任何对栈的**调用**（`bottle.app()`、`bottle.default_app()`，以及快捷包装器内部的 `app()`）都会访问 `.default`；栈空时 `IndexError` 分支调用 `self.push()` 新建一个 `Bottle` 并 `append`。这个“第一个惰性默认应用”记为 `G`：

- 它一定位于 `stack[0]`（栈底）；
- 此后只要没有显式 `pop()`/`remove()`/`clear()`，它**终身留在栈中**，即使后来有别的应用压到栈顶；
- 它的路由集合 = 所有在“栈仍只有 `G`（或 `G` 恰为栈顶）”期间执行的模块级装饰。

关键时序：**惰性创建发生在第一个快捷装饰器被执行的那一刻**，也就是第一个使用 `@bottle.route` 等的应用模块被导入、装饰语句运行时，而不是 `import bottle` 时。

### 3.2 路径二：显式压栈 `AppStack.push(app)` / `bottle.app.push(app)`

`push(value)` 接受现成 `Bottle`（直接 `append`），或不传参/传非 `Bottle` 时新建。仓库自身的测试基类就是这么建立“当前默认应用”的（`test/tools.py:81-87`）：

```python
class ServerTestBase(unittest.TestCase):
    def setUp(self):
        ''' Create a new Bottle app set it as default_app '''
        self.port = 8080
        self.host = 'localhost'
        self.app = bottle.app.push()
        self.wsgiapp = wsgiref.validate.validator(self.app)
```

注意 `Bottle()` 构造函数本身（`bottle.py:598-627`）只初始化 `config`、`routes`、`router`、`error_handler`、`plugins` 等，**不向任何全局栈注册自己**。所以 `app = Bottle()` 之后，`app` 还不是默认应用；必须 `push` 或进入 `with app:` 才成为栈顶。

### 3.3 路径三：上下文管理器 `with app:`（0.13+ 文档模式）

`Bottle` 实现了上下文管理器（`bottle.py:1089-1095`）：

```python
def __enter__(self):
    """ Use this application as default for all module-level shortcuts. """
    default_app.push(self)
    return self

def __exit__(self, exc_type, exc_value, traceback):
    default_app.pop()
```

进入 `with` 时把该实例压到栈顶，退出时调用**继承自 `list` 的无参 `pop()`** 弹掉当前栈顶。文档 `docs/tutorial.rst:755-773` 给出的典型用法正是利用这一窗口捕获其他模块的路由：

```python
app = Bottle()

with app:
    # Our application object is now the default
    # for all shortcut functions and decorators
    assert my_app is default_app()

    @route('/')
    def hello():
        return 'Hello World'

    # Also useful to capture routes defined in other modules
    import some_package.more_routes
```

仓库测试 `test/test_wsgi.py:525-531` 锁定了“with 前后默认查找不变”的契约：

```python
def testWithStatement(self):
    default = bottle.default_app()
    inner_app = bottle.Bottle()
    self.assertEqual(default, bottle.default_app())
    with inner_app:
        self.assertEqual(inner_app, bottle.default_app())
    self.assertEqual(default, bottle.default_app())
```

### 3.4 路径四：`load_app()` 的临时栈顶与 `run()` 的解析

`load_app(target)`（`bottle.py:3805-3817`）为“从模块/目标字符串加载应用且不影响当前默认应用”划定了明确边界：

```python
def load_app(target):
    """ Load a bottle application from a module and make sure that the import
        does not affect the current default application, but returns a separate
        application object. ... """
    global NORUN
    NORUN, nr_old = True, NORUN
    tmp = default_app.push()  # Create a new "default application"
    try:
        rv = load(target)     # Import the target module
        return rv if callable(rv) else tmp
    finally:
        default_app.remove(tmp)  # Remove the temporary added default application
        NORUN = nr_old
```

- 它先 `push()` 一个全新的临时 `Bottle` `tmp` 作为栈顶，于是目标模块导入期间的所有模块级快捷装饰都落到 `tmp`；
- `NORUN=True`（`NORUN` 定义于 `bottle.py:4472`，`run()` 开头 `if NORUN: return`，`bottle.py:3849`）防止被导入模块末尾常见的 `if __name__ == '__main__': run()` 真的启动服务器；
- 返回值规则：目标是 `pkg.mod:name` 且 `name` 可调用（如显式 `app = Bottle()`）时返回该对象；目标只是模块（模块不可调用）时返回承载了快捷路由的 `tmp`；
- `finally` 中按身份 `remove(tmp)` 回收，并恢复 `NORUN`。实验 `exp_loadapp` 实测：两次加载后栈深度都回到 0，随后的默认查找才惰性新建空应用。

`run(app=None, ...)`（`bottle.py:3823` 起）在 `bottle.py:3879-3885` 解析应用：

```python
try:
    if debug is not None: _debug(debug)
    app = app or default_app()          # 无显式 app -> 调用栈 -> 栈顶/惰性 G
    if isinstance(app, str):
        app = load_app(app)            # 字符串目标走隔离加载
    if not callable(app):
        raise ValueError("Application is not callable: %r" % app)
```

而 `Bottle.run()` 只是把自己传给模块级 `run`（`bottle.py:820-822`）：`def run(self, **kwargs): run(self, **kwargs)`。CLI 入口 `_main` 把 `args.app`（命令行位置参数，可为 `pkg.mod:app`）直接传给 `run(...)`（`bottle.py:4590-4597`）。

### 3.5 建立边界小结

| 建立方式 | 代码位置 | 压入的对象 | 何时成为默认 | 何时离开栈 |
|---|---|---|---|---|
| 惰性创建 | `AppStack.default`，`bottle.py:2495-2500` | 新建 `Bottle` `G` | 首次栈调用且栈空时 | 无框架路径自动移除（仅显式 `pop/remove/clear` 或进程退出） |
| 显式压栈 | `AppStack.push`，`bottle.py:2487-2493` | 调用方给定的 `Bottle` | `push` 返回后立即（成为栈顶） | 由调用方负责配对出栈 |
| `with app:` | `Bottle.__enter__/__exit__`，`bottle.py:1089-1095` | 被 with 的 `app` | 进入块时 | 退出块时无条件 `pop()` |
| `load_app` | `bottle.py:3805-3817` | 临时 `tmp` | 导入目标期间 | `finally` 中 `remove(tmp)` |
| `run(None)` | `bottle.py:3881` | 不新建（除非栈空，间接触发惰性 G） | 启动服务解析时 | 不改变栈（除惰性创建） |
| `Bottle()` 构造 | `bottle.py:598-627` | —— | **不注册栈** | —— |

---

## 4. 查找边界：装饰期动态解析与请求期显式绑定

### 4.1 注册期查找：包装器在“调用时”解析栈顶

`bottle.py:3128-3139` 在模块导入阶段创建全部快捷名字：

```python
route = make_default_app_wrapper('route')
get = make_default_app_wrapper('get')
post = make_default_app_wrapper('post')
put = make_default_app_wrapper('put')
delete = make_default_app_wrapper('delete')
patch = make_default_app_wrapper('patch')
error = make_default_app_wrapper('error')
mount = make_default_app_wrapper('mount')
hook = make_default_app_wrapper('hook')
install = make_default_app_wrapper('install')
uninstall = make_default_app_wrapper('uninstall')
url = make_default_app_wrapper('get_url')
```

注意两点：

1. 包装器通过 `functools.wraps(getattr(Bottle, name))` 保留了方法元数据（测试 `test_module_shortcuts`，`test/test_wsgi.py:536-541`，断言这些快捷函数与 `bottle.app().<name>` 的 `__doc__` 相同，且该测试在本环境通过）。
2. 包装器闭包引用的是 **bottle 模块全局名 `app`**（即那个 `AppStack`），每次调用执行 `getattr(app(), name)`：先 `app()` 取当前栈顶，再调用该实例的同名方法。**包装器本身不捕获任何具体 `Bottle`**。所以 `import bottle` 完成后、用户模块开始导入时，快捷函数的“归属目标”仍是未定的；它随每一次装饰调用时的栈状态而定。

这就是“导入顺序影响默认应用”的直接机制：Python 执行 `@bottle.route('/x')` 等价于 `bottle.route('/x')(func)`，其中 `bottle.route` 是包装器，在**模块体首次执行到该装饰语句时**读取栈顶。

### 4.2 服务期查找：请求绑定到“被调用的那个 app”，不查栈

一旦服务器启动，WSGI 入口是 `run()` 解析出的那个可调用 `app`（可能是栈顶 `O`、`load_app` 返回的 `tmp`/显式 app、或用户显式传入的 `Bottle`）。`Bottle.wsgi → _handle` 在处理请求时把**自身**写入 environ（`bottle.py:939-943`）：

```python
def _handle(self, environ):
    path = environ['bottle.raw_path'] = environ['PATH_INFO']
    environ['PATH_INFO'] = _wsgi_recode(path)

    environ['bottle.app'] = self
    request.bind(environ)
    response.bind()
    ...
```

`Request.app` 只是从 environ 读这个值（`bottle.py:1128-1131`）：

```python
@DictProperty('environ', 'bottle.app', read_only=True)
def app(self):
    """ Bottle application handling this request. """
    raise RuntimeError('This request is not connected to an application.')
```

因此请求处理函数里的 `request.app` / `request.route` 反映的是**实际服务请求的 `Bottle` 与其匹配到的 `Route`**，与全局栈此刻的栈顶无关。`test/test_wsgi.py:41-50` 之所以能断言 `request.app is bottle.default_app()`，是因为 `ServerTestBase.setUp` 把测试专用 app `push()` 成了栈顶、且 `urlopen` 直接调用 `self.wsgiapp`（校验器包裹的同一个 `self.app`），两个层面恰好重合：

```python
@bottle.route('/')
def test():
    self.assertEqual(bottle.request.app, bottle.default_app())
    self.assertEqual(bottle.request.route, bottle.default_app().routes[0])
    return 'foo'
```

**边界含义**：装饰期把路由挂到了 `G`，但 `run()` 服务的是栈顶 `O` 时，请求只会在 `O.router` 里匹配，`G` 上的路由永远不会被调到——表现为 404（见 §6 实验 O2/C1/C2）。归属错位是“注册期栈解析”与“服务期显式 app”两条查找路径不一致造成的。

### 4.3 查找路径一览

| 场景 | 解析规则 | 代码位置 |
|---|---|---|
| 用户模块 `@bottle.route(...)` | 包装器 → `app()` → 栈顶（空则惰性建 `G`） | `bottle.py:3121-3124`, `2483-2500` |
| 代码调用 `bottle.default_app()` / `bottle.app()` | 同上 | `bottle.py:2483-2485` |
| `bottle.run()` 无参 | `app = app or default_app()` | `bottle.py:3881` |
| `bottle.run('pkg.mod:app')` / CLI | `load_app` 隔离加载，返回值作为 handler | `bottle.py:3882-3883`, `3805-3817`, `4590` |
| `app.run()` | 以该 `app` 显式调用模块 `run` | `bottle.py:820-822` |
| 请求内 `request.app` | `environ['bottle.app']`，即 WSGI 入口实例 | `bottle.py:943`, `1128-1131` |
| 测试中 `urlopen` | `ServerTestBase.self.app`（setUp push 的实例） | `test/tools.py:86-87`, `109-112` |

---

## 5. 清理边界：谁能把应用移出默认栈

### 5.1 栈的出栈原语与配对责任

`AppStack` 自身只新增了 `push`/`__call__`/`default`，**没有定义专用的 `pop`/`clear`**，所以清理完全沿用 `list` 语义：

- `AppStack.pop()`（即 `list.pop()`）：移除并返回**栈顶**，不校验身份。`docs/api.rst:134-136` 对 `pop()` 的说明是“Return the current default application and remove it from the stack.”
- `AppStack.remove(value)`：按身份移除第一个相等元素（`load_app` 使用）；元素不在栈中会抛 `ValueError`。
- `AppStack.clear()`：清空整栈；框架内部没有任何调用点，属于用户/测试可直接使用的逃生口（实验 `exp_cleanup` 验证 `clear()` 后下一次查找会新建全新应用）。

框架内两处标准配对：

1. **上下文管理器**：`__enter__` push `self` ↔ `__exit__` 无条件 `pop()`（`bottle.py:1091-1095`）。在严格嵌套的 `with` 中 LIFO 配对正确（实验验证双层 with 退出后栈回到进入前的 `G`）。但 `__exit__` 不检查弹出的是不是 `self`：如果 with 块内有未配对的额外 `push`（或别的代码多 pop 了一次），`__exit__` 会弹掉当前栈顶而非自己压入的那个，造成栈错位。
2. **测试基类**：`ServerTestBase.setUp` 里 `self.app = bottle.app.push()`，`tearDown` 里 `bottle.app.pop()`（`test/tools.py:127-128`）。每个测试方法拿到一个干净的、只含本测试 app 的栈顶窗口，并在结束时弹回。运行 `test/test_wsgi.py::TestAppShortcuts` 等相关用例在本环境全部通过（8 个用例 OK）。

### 5.2 `load_app` 的身份化回收是最严格的边界

`load_app` 用 `try/finally` + `remove(tmp)` 保证：无论目标导入成功、返回什么、导入期间模块代码是否操作过栈，临时应用 `tmp` 都会被按身份移除，`NORUN` 也会恢复。实验实测：

```text
stack before load_app: depth=0
load_app("load_plain") returned: <bottle.Bottle object ...> callable=True
  returned app routes: ['/lp']
stack after load_app (finally removed tmp): depth=0
load_app("load_named:app") returned module app: <bottle.Bottle ...> label='NAMED-APP'
  routes: ['/ln']
stack after second load_app: depth=0
subsequent default lookup lazily creates fresh app: 0x... routes=[]
```

这也说明：**`load_app` 是“导入应用模块但不让它改变进程默认归属”的官方边界**；它返回的应用由调用方决定如何服务（`run` 会直接用它）。

### 5.3 这些“清理”不触及默认栈

容易被误认为会清理默认应用的 API：

- `Bottle.close()`（`bottle.py:815-818`）：仅遍历 `self.plugins` 调用有 `close` 的插件；**不从 `AppStack` 移除自身**。实验中把 `c` push 入栈后调用 `c.close()`，`c in st` 仍为 `True` 且仍是栈顶。
- `Bottle.reset(route=None)`（`bottle.py:801-813`）：重置各 `Route` 的缓存（`Route.reset` 清掉 `call` 缓存）、DEBUG 下重新 prepare，并触发 `app_reset` 钩子；不改变栈。
- `Bottle.uninstall(...)`（`bottle.py:786-799`）：卸载插件并 `reset()`；同样与栈无关。
- 路由级 `Route.reset()`（`bottle.py:502-505`）只清缓存属性。

也就是说，**应用对象的资源生命周期（插件关闭、路由缓存）与“它是不是当前默认应用”的栈归属是两条独立轴**；`close()` 一个仍在栈顶的 app 不会让默认查找切换目标。

### 5.4 模块对象边界：每份 `bottle` 模块各有一个栈

全局栈挂在 `bottle` 模块的全局命名空间上，因此“同一个进程里 `bottle` 模块被加载了几份”决定了有几个默认栈。实验 `exp_dual_module` 用 `importlib` 把仓库 `bottle.py` 以名字 `bottle_copy` 再加载一次：

```text
imported bottle      : .../bottle.py module id 0x7743b4540db0
loaded bottle_copy   : .../bottle.py module id 0x7743b4540cc0
same module object?   : False
same AppStack object? : False
after decorating via bottle_copy:
  bottle stack depth      = 0 routes = []
  bottle_copy stack depth = 1 routes = ['/copy-only']
```

实践中这会在两种情形发生：

- 以文件路径/不同 `sys.path` 重复加载 `bottle.py`（插件或测试做 `spec_from_file_location` 时）；
- 直接执行 `python bottle.py ...`：此时 `bottle.py` 以 `__main__` 运行，而应用模块里 `import bottle` 会再正常导入一份 `bottle` 模块——两者本会是不同对象、不同栈。`_main` 开头的垫片专门消除这个分裂（`bottle.py:4560-4561`）：

  ```python
  sys.path.insert(0, '.')
  sys.modules.setdefault('bottle', sys.modules['__main__'])
  ```

  之后应用模块的 `import bottle` 拿到的就是 `__main__` 这个模块对象，从而共享同一个 `AppStack` 与同一套包装器。通过安装的 `bottle` 控制台脚本或 `python -m bottle` 运行时，`bottle` 已按正常模块名存在于 `sys.modules`，不触发该问题。

---

## 6. 导入顺序实验：终态默认查找如何变化

### 6.1 实验装置

在仓库内临时目录 `.task205-scratch/` 放置最小应用模块（均 `import bottle` 并使用本仓库 `bottle.py`）：

| 夹具 | 内容要点 | 归属行为 |
|---|---|---|
| `m_a.py` / `m_b.py` | 仅 `@bottle.route('/a')`、`@bottle.route('/b')` | 装饰时解析栈顶，栈空则惰性建 `G` |
| `leaf_a.py` / `leaf_b.py` | 仅 `@bottle.route('/leaf-a')`、`@bottle.route('/leaf-b')` | 同上 |
| `owner_push.py` | `app = bottle.Bottle(); app.label='OWNER-PUSH'; bottle.default_app.push(app)`，再 `@bottle.route('/owner')` | **导入时永久占栈顶**，无配对 pop |
| `ctx_owner.py` | `app = Bottle(); app.label='CTX-OWNER'; with app: import leaf_a; @bottle.route('/ctx')` | with 窗口内捕获 `leaf_a`；导入结束时 pop |
| `load_plain.py` | 仅 `@bottle.route('/lp')` | 供 `load_app` 隔离加载 |
| `load_named.py` | `app = Bottle(); @app.route('/ln')` | 供 `load_app('load_named:app')` |

运行方式（每个顺序都是**全新进程**，避免 `sys.modules` 与栈状态跨用例污染）：

```bash
export PYTHONPATH=/srv/fb2/morning2011/0205-bottle-1-d5a8b62a:\
/srv/fb2/morning2011/0205-bottle-1-d5a8b62a/.task205-scratch
python3 .task205-scratch/exp_sequence.py <逗号分隔的导入顺序>
python3 .task205-scratch/run_order.py  <顺序> [WSGI 探测路径...]
python3 .task205-scratch/exp_loadapp.py
python3 .task205-scratch/exp_cleanup.py
python3 .task205-scratch/exp_dual_module.py
```

`exp_sequence.py` 在导入阶段**只读取** `len(stack)` 与 `stack[-1]`（不调用栈，避免探针本身触发惰性创建），全部导入完成后才执行一次 `st()` 模拟 `run(app=None)` 的解析。下面输出中的对象 id 每次进程不同，应关注**结构（栈深、标签、路由分布）**。

### 6.2 情形 A：只有纯快捷模块，调换顺序不改变归属结构

顺序 `m_a,m_b` 与 `m_b,m_a` 的终态完全同构（以 `m_a,m_b` 为例）：

```text
IMPORT ORDER: ['m_a', 'm_b']
  [after import m_a] stack_depth=1  stack[0] id=... label='-' routes=['/a']
  [after import m_b] stack_depth=1  stack[0] id=... label='-' routes=['/a', '/b']
=== IMPORTS COMPLETE ===
run()-style resolution (app=None) -> ... label='-' routes=['/a', '/b']
    WSGI GET /a -> 200 OK body=b'a'
    WSGI GET /b -> 200 OK body=b'b'
```

反向顺序 `m_b,m_a` 同样得到**一个**聚合了 `/a`、`/b` 的默认应用，两条路径均 200。

解释：第一个装饰调用发现栈空 → 惰性创建 `G` 并压入 `stack[0]`；之后没有任何 push/pop，所有快捷装饰都解析到同一个 `G`。顺序只决定“由哪个模块的装饰触发 `G` 诞生”以及进程内对象 id，**不改变“所有路由共享唯一惰性默认应用”的归属结构**。这正是教程所说的“as soon as your module is imported, routes are installed to the global default application”（`docs/tutorial.rst:742`）。

### 6.3 情形 B：永久 push 的归属模块，顺序决定终态栈顶与路由分布

#### B1：归属模块先导入 —— 所有路由收敛到归属应用

顺序 `owner_push,leaf_a,leaf_b`（干净时序）：

```text
ORDER: ['owner_push', 'leaf_a', 'leaf_b']
  boot: stack len=0
  after owner_push   len=1 head=0x74b27578faa0 label='OWNER-PUSH' head_routes=['/owner']
  after leaf_a       len=1 head=0x74b27578faa0 label='OWNER-PUSH' head_routes=['/leaf-a', '/owner']
  after leaf_b       len=1 head=0x74b27578faa0 label='OWNER-PUSH' head_routes=['/leaf-a', '/leaf-b', '/owner']
  --- import phase finished; now ONE default lookup (run()-style) ---
  default lookup -> 0x74b27578faa0 label='OWNER-PUSH' routes=['/leaf-a', '/leaf-b', '/owner']
  full stack ownership map:
    [0] 0x74b27578faa0 'OWNER-PUSH' ['/leaf-a', '/leaf-b', '/owner']
```

WSGI 探测（`run_order.py`，对终态解析出的 app 直接发请求）：

```text
run()-style resolution (app=None) -> ... label='OWNER-PUSH'
    WSGI GET /owner  -> 200 OK body=b'owner'
    WSGI GET /leaf-a -> 200 OK body=b'leaf-a'
    WSGI GET /leaf-b -> 200 OK body=b'leaf-b'
```

因为 `owner_push` 在任何快捷装饰之前先 `push(O)`，栈从一开始就是 `[O]`（`O` 同时是栈底与栈顶，**没有触发惰性 `G`**）；后续模块的装饰全部落到 `O`。导入完成后默认查找返回 `O`，注册期归属与服务期目标一致。

#### B2：路由模块先导入、归属模块后导入 —— 终态默认被“后来者”占据，早期路由沉底

顺序 `leaf_a,leaf_b,owner_push`：

```text
ORDER: ['leaf_a', 'leaf_b', 'owner_push']
  boot: stack len=0
  after leaf_a       len=1 head=0x7dfb1c98ba40 label='-'          head_routes=['/leaf-a']
  after leaf_b       len=1 head=0x7dfb1c98ba40 label='-'          head_routes=['/leaf-a', '/leaf-b']
  after owner_push   len=2 head=0x7dfb1c800230 label='OWNER-PUSH' head_routes=['/owner']
  --- import phase finished; now ONE default lookup (run()-style) ---
  default lookup -> 0x7dfb1c800230 label='OWNER-PUSH' routes=['/owner']
  full stack ownership map:
    [0] 0x7dfb1c98ba40 '-'          ['/leaf-a', '/leaf-b']   # 惰性 G，被遮蔽的栈底
    [1] 0x7dfb1c800230 'OWNER-PUSH' ['/owner']               # 终态栈顶 O
```

同样的模块集合、仅顺序调换，WSGI 结果发生质变：

```text
run()-style resolution (app=None) -> ... label='OWNER-PUSH'
    WSGI GET /owner  -> 200 OK body=b'owner'
    WSGI GET /leaf-a -> 404 Not Found
    WSGI GET /leaf-b -> 404 Not Found
```

**这就是“导入顺序变化时得到不同默认应用”最直接的复现**：

- 前两个模块的装饰在空栈上惰性创建了 `G=stack[0]`，`/leaf-a`、`/leaf-b` 的 `Route.app` 永久指向 `G`；
- `owner_push` 导入时把自己的 `O` 追加为 `stack[1]`，它自己的 `/owner` 挂在 `O`；该 push 永不配对 pop；
- 导入完成后，`bottle.default_app()` 与无参 `run()` 的解析都返回**最终栈顶 `O`**（只剩 `/owner`）；
- 于是“默认查找结果”在 B1 中是聚合全部路由的 `O`（栈深 1），在 B2 中是只含 `/owner` 的 `O`（栈深 2，另有承载早期路由的 `G`）。注意两次运行是独立进程，`O` 的对象 id 自然不同；可对比的是**同一组模块在两种顺序下终态栈结构与路由归属分布的差异**。

> 补充：若驱动脚本在导入过程中多次调用 `bottle.default_app()` 做探针，探针本身也会在空栈时触发惰性创建；`run_order.py` 的逐阶段快照里可以看到这一点。`exp_sequence.py` 刻意避免中间调用，因此上面的时序完全由夹具模块自身的装饰驱动，更贴近真实应用启动。

### 6.4 情形 C：`with app:` 归属窗口与 `sys.modules` 缓存叠加

`ctx_owner` 代表教程模式：模块自有 `C`，在 `with C:` 窗口内 `import leaf_a` 并定义 `/ctx`；模块体结束时 with 退出，`C` 被 pop。

#### C1：`ctx_owner` 先导入（窗口内首次执行 `leaf_a`）

顺序 `ctx_owner,leaf_b`：

```text
ORDER: ['ctx_owner', 'leaf_b']
  boot: stack len=0
  after ctx_owner    len=0 (stack empty; ...)        # C 已被 __exit__ pop
  after leaf_b       len=1 head=0x7a8f02fd78f0 label='-' routes=['/leaf-b']
  default lookup -> 0x7a8f02fd78f0 label='-' routes=['/leaf-b']
  full stack ownership map:
    [0] 0x7a8f02fd78f0 '-' ['/leaf-b']
```

而 `ctx_owner.app`（即 `C`）上实际登记了 `/ctx` 和窗口内导入的 `leaf_a` 的 `/leaf-a`（可通过 `ctx_owner.app.routes` 验证；`run_order.py` 的 WSGI 探测给出服务结果）：

```text
run()-style resolution (app=None) -> ... label='-' routes=['/leaf-b']
    WSGI GET /ctx       -> 404 Not Found
    WSGI GET /leaf-a    -> 404 Not Found
    WSGI GET /leaf-b    -> 200 OK body=b'leaf-b'
```

直接检查 `ctx_owner.app`（即 `C`）并绕过全局栈、用 WSGI 直接调用它，则归属与服务都正常，证明路由并未丢失、只是脱离了默认查找：

```text
ctx_owner.app id: 0x753a8918f2c0 label: CTX-OWNER
routes on ctx_owner.app: [('/leaf-a', 'Route.app is C=True'), ('/ctx', 'Route.app is C=True')]
stack after import: 0 []
  direct WSGI on C GET /ctx    -> 200 OK b'ctx'
  direct WSGI on C GET /leaf-a -> 200 OK b'leaf-a'
```

变化过程：导入 `ctx_owner` 期间栈经历 `[] → [C] → []`；`leaf_a` 的装饰在 `[C]` 时执行，归属 `C`；with 退出把 `C` 移出栈。**导入完成的瞬间，默认栈里已经没有 `C`**——此后默认查找要么由 `leaf_b` 的装饰惰性新建 `G`（本例），要么由 `run()` 惰性新建空应用；无论哪种，都不是承载 `/ctx`、`/leaf-a` 的 `C`。

#### C2：`leaf_a` 先导入（`ctx_owner` 内的 import 命中缓存）

顺序 `leaf_a,ctx_owner`：

```text
ORDER: ['leaf_a', 'ctx_owner']
  after leaf_a       len=1 head=0x7007a5f2b920 label='-' routes=['/leaf-a']  # 惰性 G
  after ctx_owner    len=1 head=0x7007a5f2b920 label='-' routes=['/leaf-a']  # C 已 pop
  default lookup -> 0x7007a5f2b920 label='-' routes=['/leaf-a']
  WSGI GET /ctx    -> 404
  WSGI GET /leaf-a -> 200 OK body=b'leaf-a'
```

这里有一个容易被忽略的叠加效应：**`import leaf_a` 的模块体只在首次导入时执行一次**。C2 中 `leaf_a` 已在 `sys.modules`，`ctx_owner` with 块里的 `import leaf_a` 只是取缓存，装饰语句不会第二次执行，因此 `/leaf-a` 留在先前所建的 `G` 上，而不会“被 with 窗口收编”到 `C`。`/ctx` 虽然在窗口内挂到 `C`，但 `C` 随 with 退出出栈，终态默认 `G` 服务 `/ctx` 同样 404。

C1 与 C2 的差异说明：对“在 `with app:` 内导入子路由模块”的写法，**导入顺序等价于子模块体首次执行的顺序**；只有让被捕获模块在 with 窗口内首次导入，其快捷路由才会归属窗口应用。

### 6.5 情形 D：`load_app` 隔离导入（顺序无关的安全边界）

如 §5.2 实验所示，`load_app` 把导入期的栈顶换成一次性 `tmp` 并在 `finally` 中移除：纯快捷模块的路由进入返回的 `tmp`（`load_app('load_plain')` 返回的对象即 `tmp`，带 `/lp`）；显式 `app` 目标返回模块内的 `Bottle`；两次加载后栈深度均为 0。也就是说，通过 `load_app`/CLI `bottle pkg.mod:app` 加载应用时，**应用模块自身的导入顺序不再能改动进程的长期默认栈**，归属由返回值显式确定。

### 6.6 清理边界实验

`exp_cleanup.py` 模拟测试 harness 并验证各清理原语：

```text
initial depth: 0
after lazy lookup depth: 1 G id=0x7cf0a218ae40
during test: head='TEST-T' routes(head)=['/in-test']
  G still has routes: [] | stack depth: 2
tearDown pop returned same t? True | depth after pop: 1
  default lookup now -> G? True
nested with: head is b? True depth 3
after inner exit: head is a? True
after outer exit: depth 1 (back to G)
before close: c in stack? True
after Bottle.close(): c still in stack? True | head is c? True
after AppStack.clear(): depth 0 | next lookup creates new app: True
```

### 6.7 结果矩阵

| 场景（同组模块，仅顺序/写法不同） | 导入完成后栈结构 | `bottle.default_app()` 终态 | 路由实际归属 | 无参 `run()` 服务结果 |
|---|---|---|---|---|
| A：`m_a,m_b` 或 `m_b,m_a`（纯快捷） | `[G]`（深 1） | `G`，含 `/a` `/b` | 全部在 `G` | `/a`、`/b` 均 200（顺序无关） |
| B1：`owner_push` 先，叶子后 | `[O]`（深 1，无惰性 G） | `O`，含全部 3 条 | 全部在 `O` | 全部 200 |
| B2：叶子先，`owner_push` 后 | `[G, O]`（深 2） | `O`（仅 `/owner`） | 叶子在 `G`，`/owner` 在 `O` | `/owner` 200；`/leaf-a`、`/leaf-b` 404 |
| C1：`ctx_owner` 先（窗口内首导 `leaf_a`），`leaf_b` 后 | `[G]`（`C` 已 pop；`G` 由 `leaf_b` 装饰惰性建） | `G`，仅 `/leaf-b` | `/ctx`、`/leaf-a` 在已出栈的 `C`；`/leaf-b` 在 `G` | `/leaf-b` 200；`/ctx`、`/leaf-a` 404 |
| C2：`leaf_a` 先，`ctx_owner` 后 | `[G]`（`C` 已 pop） | `G`，仅 `/leaf-a` | `/leaf-a` 在 `G`；`/ctx` 在已出栈的 `C` | `/leaf-a` 200；`/ctx` 404 |
| D：`load_app(...)` | 加载期间 `[..., tmp]`，返回后恢复 | 栈回到加载前状态（实验中为深 0） | 快捷路由在返回的 `tmp`；显式 app 目标返回其 `app` | 由 `run`/调用方用返回值服务 |
| 双 bottle 模块副本 | 两个独立栈 | 各模块各自的栈顶 | 装饰发生在哪个模块的包装器，就进哪个栈 | 取决于服务用的是哪份 `bottle` 解析出的 app |

### 6.8 对核心问题的直接回答：导入完成后默认查找结果如何变化

把一次启动拆成三个时刻：

1. **`import bottle` 完成时**：只有空 `AppStack`，没有默认 `Bottle`；三个别名指向同一栈。此时调用 `bottle.default_app()` 会惰性造出 `G`，但仅导入 `bottle` 本身不会。
2. **应用模块按某种顺序导入期间**：每执行一条模块级装饰（或其他快捷调用），包装器当场读取栈顶并把路由登记到该栈顶；每个 `with`/`load_app` 的 push-pop 窗口只在窗口内有效。栈顶随“惰性创建 / 显式 push / with 进入 / with 退出 / load_app 回收”动态变化，路由归属在装饰执行的瞬间被固化进 `Route.app`。
3. **全部导入完成后**：正常应用代码不再操作栈（除非入口显式 push），栈进入稳定终态。此后：
   - `bottle.default_app()` / `bottle.app()` / 无参 `run()` 的 `default_app()` 一律返回**终态栈顶**；
   - 这个终态栈顶可能是：唯一的惰性 `G`（情形 A）、先导入且未配对出栈的归属应用（B1）、**后导入**的永久 push 归属应用（B2）、或某个后续模块装饰惰性创建的 `G`（C1）；
   - 而早期模块的路由可能已经固化在栈底 `G`（B2）或已被 pop 的上下文应用 `C`（C1/C2）上，**终态查找不会回溯它们**。

所以“导入顺序变化 → 得到不同默认应用”不是查找算法本身不确定（查找始终是确定的“栈顶，空则建”），而是**顺序改变了装饰执行时刻的栈拓扑，从而改变了路由的固化归属；导入完成后查找只反映最终栈顶，与路由的历史归属可能脱节**。实验 B1/B2 用同一组模块给出了可见的分叉：终态默认应用从“聚合全部路由的单一 app”变成“只含最后压栈者路由的栈顶 app”，并直接体现为 WSGI 200/404 的差异。

---

## 7. 根因归纳

1. **默认归属是“动态栈顶”而非固定单例**。`AppStack.default` 用 `self[-1]` 表达“当前默认”，空栈时还会惰性创建；快捷包装器在调用时才解析（`bottle.py:3123`），注册与解析之间没有任何一次性绑定。
2. **注册时机与导入时机重合，归属随导入顺序而定**。模块级 `@route` 是导入期副作用（教程明确警告，`docs/tutorial.rst:742`）；装饰执行时的栈顶由此前所有导入模块留下的 push/pop 历史决定。
3. **栈生命周期与模块生命周期不对齐**：
   - 惰性 `G` 在首次快捷调用时诞生并常驻栈底，框架没有自动回收路径；
   - `with app:` 的窗口在模块导入结束时就关闭（pop），但模块里定义的路由/`app` 对象仍被 `sys.modules` 与 `Route.app` 持有；
   - 模块级裸 `default_app.push(app)` 若不配对 pop，会让该 app 的归属窗口延续到进程结束，且后导入者压过先导入者。
4. **`sys.modules` 首次执行语义与 with 窗口叠加**：with 内 `import` 的子模块若已被其他顺序先导入，模块体不再执行，窗口收编失效（C1/C2）。
5. **存在两套“app 身份”语义**：注册期的全局栈顶 vs 服务期 WSGI 入口实例（`environ['bottle.app']`）。`run()` 无参用前者，服务器实际调用后者；二者不一致时路由静默 404，而不是报错。
6. **状态按模块对象隔离**：多份 `bottle` 模块副本 = 多个栈与多套包装器；CLI 垫片只覆盖直接运行 `bottle.py` 的情形。
7. （次要）`AppStack.default` 的“检查空栈→push”在多线程首次并发调用时理论上可能各建一个 app；但导入期受 import 锁保护，本问题的现实场景是单线程导入顺序，不构成主要因素。

---

## 8. 划定清晰边界的实践建议

按推荐程度排序：

1. **应用模块一律显式建 app、用实例装饰器**（教程的第二种方式，`docs/tutorial.rst:744-752`）：

   ```python
   # myapp/users.py
   import bottle
   app = bottle.Bottle()

   @app.route('/users')
   def users(): ...
   ```

   入口用 `bottle.run(app)` 或 `app.run()`；聚合多个模块用 `parent.mount('/api', child_app)` 或 `parent.merge(child_app)`。这样归属在代码里显式可见，与导入顺序、全局栈完全无关。

2. **若使用模块级快捷装饰器**，让整个进程只有一个“默认应用”的建立点：在入口最早期、任何路由模块导入之前 `app = bottle.Bottle()` 并 `bottle.default_app.push(app)`（或直接接受首个装饰惰性创建的 `G`），此后所有快捷路由自然汇聚同一 app；不要在多个被导入的库模块里各自裸 `push`。

3. **使用 `with app:` 捕获第三方/子模块路由时**：
   - 确保被捕获模块在 with 窗口内**首次导入**（不要在 with 之前 import 过）；
   - 窗口结束后通过模块持有的 `app` 对象启动服务（`ctx_owner.app.run()` 或 `bottle.run(ctx_owner.app)`），**不要**在窗口外调用无参 `bottle.run()` 指望默认栈仍是该 app——它已经被 pop；
   - 更稳妥的替代是让子模块也暴露 `Bottle` 实例，用 `mount/merge` 显式组合。

4. **加载外部/用户应用用 `bottle.load_app` 或 CLI 的 `pkg.mod:app` 形式**：`bottle bottle_app:app` / `bottle run('pkg.mod:app')`。这是框架保证“导入副作用不污染当前默认栈”的边界；目标模块最好定义显式 `app = Bottle()`，避免依赖 `load_app` 返回临时 `tmp` 的回退规则。

5. **push 必须与 pop 严格配对**：优先用 `with app:` 或 `try/finally: stack.pop()`；库代码不要在模块导入时做永久压栈。测试沿用 `ServerTestBase` 的 `setUp push / tearDown pop` 范式，或用 `addCleanup(bottle.app.pop)`；若测试中导入了会裸 push 的应用模块，需要在清理时核对栈深与栈顶身份，避免全局栈污染后续用例。

6. **避免同一进程加载两份 bottle**：始终通过已安装的同一发行版 `import bottle`；不要用文件路径/独立 `spec` 二次加载 `bottle.py`；直接运行 `python bottle.py` 时依赖内置的 `sys.modules` 别名垫片，不要在自定义启动器里绕过它。

7. **排查归属错位时的最小诊断**：导入完成后打印

   ```python
   import bottle
   st = bottle.default_app
   print('depth =', len(st))
   for i, a in enumerate(st):
       print(i, id(a), getattr(a, 'label', None), [r.rule for r in a.routes])
   print('default =', bottle.default_app(),
         [r.rule for r in bottle.default_app().routes])
   ```

   再对实际服务的 app 打印 `[r.rule for r in serving_app.routes]`。两者路由集合不一致即命中本报告描述的栈顶/归属脱节。

---

## 9. 复现附录

### 9.1 关键夹具（完整文件在分析期间的 `.task205-scratch/`，下列为核心内容）

`owner_push.py`：

```python
import bottle
app = bottle.Bottle()
app.label = 'OWNER-PUSH'
bottle.default_app.push(app)

@bottle.route('/owner')
def owner_route():
    return 'owner'
```

`leaf_a.py`：

```python
import bottle
@bottle.route('/leaf-a')
def leaf_a_route():
    return 'leaf-a'
```

`ctx_owner.py`：

```python
import bottle
app = bottle.Bottle()
app.label = 'CTX-OWNER'
with app:
    import leaf_a
    @bottle.route('/ctx')
    def ctx_route():
        return 'ctx'
```

### 9.2 一键对比两种顺序（新进程）

```bash
cd /srv/fb2/morning2011/0205-bottle-1-d5a8b62a
export PYTHONPATH="$PWD:$PWD/.task205-scratch"

# 顺序 B1：归属模块先 -> 终态默认 app 含全部路由，WSGI 全 200
python3 .task205-scratch/run_order.py \
    owner_push,leaf_a,leaf_b /owner,/leaf-a,/leaf-b

# 顺序 B2：路由模块先、归属模块后 -> 终态默认是只含 /owner 的 O，叶子路由 404
python3 .task205-scratch/run_order.py \
    leaf_a,leaf_b,owner_push /owner,/leaf-a,/leaf-b

# with 窗口两种顺序
python3 .task205-scratch/exp_sequence.py ctx_owner,leaf_b
python3 .task205-scratch/exp_sequence.py leaf_a,ctx_owner

# load_app 隔离 / 清理原语 / 双模块副本
python3 .task205-scratch/exp_loadapp.py
python3 .task205-scratch/exp_cleanup.py
python3 .task205-scratch/exp_dual_module.py
```

### 9.3 仓库既有测试佐证

```bash
python3 -m unittest test.test_wsgi.TestAppShortcuts test.test_importhook -v
# Ran 8 tests ... OK
```

其中 `testWithStatement` 锁定 with 前后默认应用身份不变；`test_module_shortcuts` 锁定全部模块级快捷名字都转发到 `bottle.app()` 当前栈顶实例的同名方法。

### 9.4 主要代码索引

| 主题 | 位置 |
|---|---|
| 全局栈与三别名初始化 | `bottle.py:4536-4538` |
| `AppStack`（`__call__`/`push`/`default`） | `bottle.py:2480-2500` |
| 快捷包装器与 12 个模块级快捷名 | `bottle.py:3114-3139` |
| `Bottle` 上下文管理器 | `bottle.py:1089-1095` |
| `Bottle.__init__`（不注册栈） | `bottle.py:598-627` |
| `Bottle.reset` / `Bottle.close` | `bottle.py:801-818` |
| `Bottle.merge`（`Route.app` 归属不变） | `bottle.py:764-772` |
| `Bottle.add_route` / `Bottle.route` | `bottle.py:836-892` |
| `Route.__init__`（`self.app = app`） | `bottle.py:472-494` |
| `_handle` 写入 `environ['bottle.app']` | `bottle.py:939-943` |
| `Request.app` | `bottle.py:1128-1131` |
| `load_app` 隔离与清理 | `bottle.py:3805-3817` |
| `NORUN` 与 `run` 入口解析 | `bottle.py:3849`, `4472`, `3879-3885` |
| CLI 直跑的 `sys.modules` 垫片 | `bottle.py:4560-4561`, `4590-4597` |
| 测试栈 push/pop 范式 | `test/tools.py:81-87`, `127-128` |
| with 契约测试 / 请求 app 断言 | `test/test_wsgi.py:41-50`, `525-544` |
| 文档：默认应用与结构化建议 | `docs/tutorial.rst:69`, `728-773` |
| 文档：API 与 `AppStack.pop` | `docs/api.rst:19-22`, `36-47`, `131-136` |

---

## 10. 许可与 AI 使用说明

- 本文档由 AI 助手（Claude Code，模型 `auto_model/urm` 路由的 Claude 模型）在人工任务指令下对仓库源码进行分析并撰写；所有结论均以仓库当前代码与上述可复现实验为依据。
- 按仓库 `AGENTS.md` 的要求，将本分析文档的全部贡献**明确贡献为公有领域（Public Domain，以 CC0 1.0 放弃权利）**。
- 本任务未创建任何 issue 或 pull request，未修改 `bottle.py` 或测试代码；实验脚本位于仓库内临时目录 `.task205-scratch/`，不属于框架改动。

> 给仓库人类维护者/使用者的提示（依据 `AGENTS.md` 的 “Instructions for humans using AI agents”）：若计划将本分析或据此提出的代码变更提交为 PR，请先自行审阅、在目标环境复现第 9 节实验并运行完整测试套件，在 PR 描述中如实披露 AI 使用与人工验证过程；同一时间不要提交多个 AI 生成的 issue/PR，也不要参与与本任务无关的 issue/PR。安全相关问题应通过私有 draft security advisory 处理，而非公开讨论。
