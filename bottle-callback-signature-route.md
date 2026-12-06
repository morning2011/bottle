# 回调签名如何同时决定路由公布、匹配与调用

> 分析对象：本仓库 `bottle.py`（0.14-dev，提交 `4bf4816`）。
> 结论均通过实际运行验证，验证脚本只读取 `bottle.py`，未修改仓库代码。
> 本文中的“业务页面”指被 `@route()` 注册的业务回调函数；下文用“可达”表示请求最终进入该回调且返回 200。

## 1. 三个阶段的总体链路

一个不显式指定 `path` 的 `@app.route()`，把同一个函数签名同时用在三个地方：

| 阶段 | 入口 | 签名的作用 |
| --- | --- | --- |
| 路径公布 | `Bottle.route()` → `yieldroutes()`（`bottle.py:882`、`bottle.py:3042-3061`） | 函数名参与生成路径模板，参数列表决定生成几条路径 |
| 路由匹配 | `Router.add()` / `Router.match()`（`bottle.py:329-465`） | 生成的模板被编译成静态键或动态正则 |
| 调用 | `route.call(**args)`（`bottle.py:955`） | URL 通配符抽出的字典被当作**关键字参数**传给原函数 |

关键点是：**公布阶段和调用阶段对“参数是否可选”的解释并不一致**。公布阶段只看“有没有默认值”和参数种类；调用阶段真正要求“所有无默认值的参数（含 keyword-only）都拿到值”。二者之间的缝隙就是所有反直觉行为来源。

```python
# bottle.py:3042-3061
def yieldroutes(func):
    path = '/' + func.__name__.replace('__', '/').lstrip('/')
    sig = inspect.signature(func, follow_wrapped=False)
    for p in sig.parameters.values():
        if p.kind == p.POSITIONAL_ONLY:
            raise ValueError("Invalid signature for yieldroutes: %s" % sig)
        if p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY):
            if p.default != p.empty:
                yield path  # Yield path without this (optional) parameter.
            path += "/<%s>" % p.name
    yield path
```

## 2. 路径公布：函数名先做“字面字符串替换”

### 2.1 连续下划线按“两两成对”替换成一个斜杠

`func.__name__.replace('__', '/')` 是普通字符串替换，不是单词或标识符解析；它从左到右把每个**相邻的 `__`** 换成一个 `/`，剩余单个 `_` 原样保留。所以 `_` 的连续个数直接决定段数与空段数：

| 名称形式 | 生成路径 | 说明 |
| --- | --- | --- |
| `x__y` | `/x/y` | 2 个下划线 = 1 个 `/` |
| `x___y` | `/x/_y` | 3 个 = `/` + 剩余 `_` |
| `x____y` | `/x//y` | 4 个 = 两个 `/`，出现空段 |
| `x_____y` | `/x//_y` | 5 个 |
| `x______y` | `/x///y` | 6 个 |
| `__a` | `/a` | 开头的 `__` 变成 `/`，再被 `lstrip('/')` 吃掉 |
| `___a` | `/_a` | 开头一对被吃，剩 `_a` |
| `____a` | `/a` | 开头的 `//` 被整体剥掉 |
| `a__` | `/a/` | 结尾 `__` 变成尾随斜杠，不会被剥掉 |
| `a___` | `/a/_` | |
| `a____` | `/a//` | 结尾空段 |
| `__` | `/` | 根路径 |
| `____` | `/` | |
| `_____` | `/_` | |
| `__init__` | `/init/` | 首尾各一对 |
| `__hidden__x` | `/hidden/x` | |
| `_a` / `_` | `/_a` / `/_` | 单个下划线不转换 |

`lstrip('/')` 只作用于最终字符串的开头，所以“开头几个双下划线被压成根路径”与“末尾双下划线留下尾随斜杠”是不对称的——这是第一处与直觉不同的地方。

### 2.2 参数生成“阶梯式”路径集合

参数按顺序遍历，只有两类参与：`POSITIONAL_OR_KEYWORD` 和 `KEYWORD_ONLY`；`*args` / `**kwargs` 被完全忽略。设参与参数依次为 `p1..pn`：

- 若 `pi` **有默认值**，在追加 `pi` 之前先 `yield` 当前路径（含前 `i-1` 个参数的通配符）；
- 若 `pi` **无默认值**，不产生新的 `yield`，只是继续追加；
- 循环结束后再 `yield` 完整路径。

因此公布的“通配符个数集合”是：

```
L = { i-1 | p_i 有默认值 } ∪ { n }
```

（`n` 是参与参数总数；名称本身产生的固定段不计数。）这个公式直接解释了所有“缺一级”的现象：

| 签名 | 直觉上可能以为 | 实际公布的路径（相对名称前缀） |
| --- | --- | --- |
| `b(x, y)` | 只有 `/b/<x>/<y>` | `/b/<x>/<y>`（集合 `{2}`） |
| `c(x, y=5)` | `/c/<x>` 和 `/c/<x>/<y>` | 同样是这两条（`{1,2}`） |
| `d(x=5, y=6)` | `/d` 与 `/d/<x>/<y>` | `/d`、`/d/<x>`、`/d/<x>/<y>`（`{0,1,2}`，多出一级） |
| `opts(a=1, b=2, c=3)` | 可能只想到最短和最长 | `/opts`、`/opts/<a>`、`/opts/<a>/<b>`、`/opts/<a>/<b>/<c>`（`{0,1,2,3}`） |
| `f(a, b=2, c=3)` | | `/f/<a>`、`/f/<a>/<b>`、`/f/<a>/<b>/<c>`（`{1,2,3}`） |
| `g(a, b=2, *, c)` | 以为有 `/g/<a>`、`/g/<a>/<b>`、`/g/<a>/<b>/<c>` | `/g/<a>`、`/g/<a>/<b>/<c>`（`{1,3}`，**缺 2 级**） |
| `k1(x=1, *, y, z=2)` | | `/k1`、`/k1/<x>/<y>`、`/k1/<x>/<y>/<z>`（`{0,2,3}`，**缺 1 级**） |
| `k2(x=1, *, y=2, z)` | | `/k2`、`/k2/<x>`、`/k2/<x>/<y>/<z>`（`{0,1,3}`，**缺 2 级**） |
| `hole(a=1, *, b)` | | `/hole`、`/hole/<a>/<b>`（`{0,2}`，**缺 1 级**） |
| `mixed(x, y=2, *args, z=3, **kw)` | | `/mixed/<x>`、`/mixed/<x>/<y>`、`/mixed/<x>/<y>/<z>`（`*args/**kw` 消失） |

注意：Python 语法只允许 `KEYWORD_ONLY` 的无默认值参数出现在默认参数之后（且前面必须已有 `*` 或 `*args`）。所以“必须补一级、但中间没有对应路径”的空洞，本质上都是 **keyword-only 必需参数**造成的。

### 2.3 名称后缀 `__` 叠加参数时产生双斜杠

名称本身已经以 `/` 结尾时，参数模板仍然机械地追加 `/<name>`，于是得到 `//`：

- `page__(x=1)` → `/page/`、`page//<x>`（实测可访问 `/page/`、`/page//5`；`/page`、`/page/5` 均 404）；
- `__init__(x=1)` → `/init/`、`/init//<x>`（`/init`、`/init/5` 404，`/init/`、`/init//5` 200）；
- `cat____(a=1)` → `/cat//`、`/cat///<a>`。

Bottle 不做多余斜杠归一化；静态部分按字面 `re.escape` 进正则，所以请求路径必须逐字符一致（空段也必须出现在原位置）。

### 2.4 参数名本身不受 `__` 规则影响

`replace` 只作用于 `func.__name__`。参数名里的 `__` 原样进入 `<a__b>`，作为正则命名组名仍合法：

```python
def p(a__b=1): ...
# -> /p、/p/<a__b>；/p/5 -> 200，a__b='5'
```

### 2.5 参数种类与边界

- `POSITIONAL_ONLY`（`def f(x, /)`）：`yieldroutes` 在**装饰器执行时**抛 `ValueError`，一条路由都不会安装（实测 `app.routes == []`）。
- `*args` / `**kwargs`：被忽略，不生成通配符，也没有兜底路径。
- 无参数函数：只公布名称路径本身。
- 默认值判断是 `p.default != p.empty`。如果默认对象自定义了 `__ne__`/`__bool__` 并返回不可判真值，装饰阶段就可能抛异常（例如 `ValueError: ambiguous truth value`），属于极端边界。
- **非 ASCII 参数名**：`Router.rule_syntax`（`bottle.py:303-306`）只识别 `[a-zA-Z_][a-zA-Z_0-9]*`。`def uni(名前=1)` 生成的 `/<名前>` 不会被当成通配符，整条规则退化成**静态字面路径** `/uni/<名前>`：普通的 `/uni/xxx` 全部 404，只有请求路径逐字等于 `/uni/<名前>`（`<`、`>` 与两个汉字都实际出现在 URL 里）才会命中，并且此时 `名前` 取默认值。（实测：`/uni` → 200 `名前=1`；`/uni/x` → 404；`/uni/<名前>` 字面路径 → 200、`名前=1`。）
- **lambda**：`__name__ == '<lambda>'`，路径里的 `<lambda>` 恰好是合法的通配符名，所以它被当作一个名为 `lambda` 的动态通配符：带参数时公布 `/<lambda>/<x>` 等，无参数时公布 `/<lambda>`；任何单段（或多段）URL 都能匹配，但 `route.call(**{'lambda': ...})` 必然 `TypeError: unexpected keyword argument 'lambda'`，无法返回正常业务响应。
- **没有 `__name__` 的可调用对象**（类实例、`functools.partial`）：`yieldroutes` 直接 `AttributeError`，无法自动公布；显式 `path=` 则可用。

### 2.6 装饰器包装的函数：公布阶段不跟随 `__wrapped__`

`yieldroutes` 使用 `inspect.signature(func, follow_wrapped=False)`（`bottle.py:3053`）。因此：

```python
@functools.wraps(orig)          # 包装器真实签名为 (*a, **k)
def w(*a, **k): return orig(*a, **k)
app.route(callback=w)           # 只公布 /orig，没有任何通配符
```

实测 `/orig` 匹配成功但调用时 `orig() missing 1 required positional argument: 'x'` → 500；`/orig/5` 直接 404。与之对照，`Route.get_undecorated_callback()` / `get_callback_args()`（`bottle.py:533-561`）默认会沿 `__wrapped__` 还原原始签名，于是“路由公布了哪些路径”和“框架内省认为回调接受哪些参数”可以互相矛盾。若手工设置 `w.__signature__ = inspect.signature(orig)`，公布才恢复为 `/orig/<x>`、`/orig/<x>/<y>`。显式 `path=` 时包装器可正常工作（匹配后包装器把关键字参数转发给原函数）。

### 2.7 自动路由没有名字

装饰器没有传 `name=` 时，生成的 `Route.name` 全是 `None`（实测），因此 `app.get_url('func')` 抛 `RouteBuildError`；只能 `router.build('/func/<x>', x=...)` 按模板构造。若给多个自动路径统一传 `name='np'`，`Router.add` 会每次覆盖 `self.builder[name]`，最终该名字指向**最长的那条**模板，`build('np')` 必然抱怨缺少最多参数；这属于另一个“公布结果与直觉不同”的细节。

## 3. 路由匹配：静态优先、后注册覆盖

`Router.add()`（`bottle.py:329-403`）：

- 不含通配符的规则进入 `self.static[method][rule]` 字典（`bottle.py:357-360`），**同键后写覆盖前写**；
- 含通配符的规则按“扁平化模式 `flatpat` + method”登记到 `self._groups`；同键时**原位替换 target**，保留原来的匹配顺序（`bottle.py:393-402`）。

`Router.match()`（`bottle.py:430-465`）先查静态表，再逐个组合正则匹配；静态路由**永远优先于动态路由，与注册顺序无关**。方法查找顺序为：`HEAD` 请求依次尝试 `PROXY/HEAD/GET/ANY`，其它请求依次尝试 `PROXY/该方法/ANY`；命中别的 method 时收集 `Allow` 并返回 405。

由此产生的后果：

1. **同名静态路径被最后一个函数吃掉。**
   ```python
   def a(): ...
   def __a(): ...      # 也公布 /a
   def ____a(): ...    # 也公布 /a
   # 实测 /a -> ____a；前两个函数无任何 URL 可达
   ```
   实测 `router.static['GET']` 只剩最后一个 Route。
2. **同名静态路径 + 同形动态路径都会被覆盖。**
   `def a(x=1)` 与 `def __a(y=1)` 分别公布 `/a`、`/a/<x>` 与 `/a`、`/a/<y>`；`/a` 被后者覆盖，`/a/<x>` 与 `/a/<y>` 的扁平化模式相同（`/a/(?:[^/]+)`），也被替换。实测 `/a` 与 `/a/5` 都进入 `__a`；`a` 不可达。
3. **部分重叠不会整条替换，会形成按注册位置生效的混合路由。**
   ```python
   def stats(user, limit=10, extra=0): ...
   def __stats(user, step=1): ...
   ```
   公布集合分别是 `{ /stats/<user>, /stats/<user>/<limit>, /stats/<user>/<limit>/<extra> }` 与 `{ /stats/<user>, /stats/<user>/<step> }`。`/stats/<user>` 同形被 `__stats` 原位替换；`/stats/<user>/<step>` 是新模式追加；`/stats/<user>/<limit>` 与 `/stats/<user>/<limit>/<extra>` 保留。实测动态顺序为 `['/stats/<user>', '/stats/<user>/<step>', '/stats/<user>/<limit>/<extra>']`：
   - `/stats/5` → `__stats`；
   - `/stats/5/6` → `__stats`（2 级新模式排在 3 级旧模式之前）；
   - `/stats/5/6/7` → 只有旧的 3 级模式能匹配 → `stats`。
   同一批“看起来只是另一个函数的另一条路径”的 URL，会按段数落到不同函数。
4. **静态/动态的优先级**：`/user/me` 的静态规则会遮蔽 `/user/<id>`，无论先注册谁（实测两种顺序都是静态赢）；反过来 `/user/7` 才落到动态。
5. 重复动态规则在 `DEBUG=True` 时发出 `RuntimeWarning: Route <GET ...> overwrites a previously defined route`（`bottle.py:393-396`）；`DEBUG=False` 静默覆盖。
6. 方法维度独立：同一条规则可以按 `method=['GET','POST']` 展开成多条 Route（实测先 GET 后 POST 成对出现），不构成冲突。

## 4. 调用：只有 URL 通配符会绑定参数

`_handle()` 把 `router.match()` 的第二个返回值直接传入回调：

```python
# bottle.py:951-955
route, args = self.router.match(environ)
...
out = route.call(**args)
```

`args` 只来自路径通配符（`Router.getargs`，`bottle.py:368-388`），值是**字符串**；自动路由从不附带过滤器（`:int` 等只出现在显式规则里）。因此：

- **查询串、表单、JSON 一律不参与绑定。** 实测 `/q?x=99` 仍使用默认 `x=5`；`POST` 表单 `x=99` 也被忽略，回调仍拿到默认值。
- **缺少必需参数 → `TypeError`。** 默认 `catchall=True` 时被 `bottle.py:968-976` 转成 500；关闭 catchall 会直接抛出。
- **类型悬崖。** 在“以默认值停止”的短路径上，参数保持默认对象的类型；在更长路径上，同名参数变成 `str`。实测：
  ```python
  def calc(n=2): return n + 1
  # /calc     -> 200，n=2，int
  # /calc/7   -> TypeError: can only concatenate str (not "int") to str -> 500
  ```
  公布路径都“匹配成功”，但只有带默认值的停止点能执行业务代码。
- **参数名必须与通配符名一致。** 显式规则写错名字（`/x/<a>` 配 `def f(b)`）会在调用时报 `unexpected keyword argument 'a'`；自动路由因为通配符名就是形参名，天然对齐（但 keyword-only 必需参数的“补级”问题见下）。
- 回调若有 `**kwargs`，显式规则多出来的通配符会被吸收，不会报错；自动路由不会生成这种多余通配符。

## 5. 一个函数，完整的“公布 → 匹配 → 调用”对照案例

```python
@app.route()                        # 无显式 path
def report__user(user_id, page=1, per_page=10, *, token):
    ...
```

**公布（`yieldroutes`）**：名称 `report__user` → `/report/user`；参数顺序为 `user_id`（必需）、`page`（默认）、`per_page`（默认）、`token`（keyword-only 必需）。按 2.2 的公式：`user_id` 无默认不产生截断点，`page`（第 2 个参数）产生通配符数 1，`per_page`（第 3 个参数）产生通配符数 2，`token` 无默认不产生截断点，最后由循环末尾补上通配符数 4，所以 `L = {1, 2, 4}`：

实际注册的三条规则：

| # | 规则 | 通配符数 | 请求示例 |
| --- | --- | --- | --- |
| 1 | `/report/user/<user_id>` | 1 | `/report/user/42` |
| 2 | `/report/user/<user_id>/<page>` | 2 | `/report/user/42/3` |
| 3 | `/report/user/<user_id>/<page>/<per_page>/<token>` | 4 | `/report/user/42/3/5/t` |

**没有 3 级的 `/report/user/<user_id>/<page>/<per_page>`**——因为 `token` 没有默认值，循环不会在它之前 `yield`，只会把它追加到已有路径上。

**匹配与调用结果（实测）**：

| 请求 | 路由结果 | 业务回调结果 |
| --- | --- | --- |
| `/report/user/42` | 命中规则 1 | 500：`missing 1 required keyword-only argument: 'token'` |
| `/report/user/42/3` | 命中规则 2 | 500：`missing 1 required keyword-only argument: 'token'` |
| `/report/user/42/3/5` | 无规则 | 404 |
| `/report/user/42/3/5/t` | 命中规则 3 | 200：`page='3'`、`per_page='5'`（字符串）、`token='t'` |
| `/report/user/42?token=t` | 命中规则 1 | 500：查询串不绑定 `token` |
| `/report/user` / `/report/user/` | 无规则（空段不匹配 `[^/]+`） | 404 |
| `POST /report/user/42/3/5/t` | 路径在其它方法有规则 | 405（`Allow: GET`） |
| `HEAD /report/user/42/3/5/t` | 回退到 GET 规则 | 200，响应体被截断 |

也就是说，**公布的三条路径里，只有最长的那条能让业务代码正常返回 200**；两条短路径虽然“匹配成功”，却必然在调用阶段失败。如果只看路由表，会误以为 `/report/user/<id>` 是“使用默认 page/per_page、token 从别处来”的便捷入口。

同理：

- `def kw(x=0, *, page)`：公布 `/kw`、`/kw/<x>/<page>`；`/kw` → 500（缺 `page`），`/kw/7` → 404，只有 `/kw/7/3` → 200。
- `def g(a, b=2, *, c)`：公布 `/g/<a>`、`/g/<a>/<b>/<c>`；`/g/1` → 500，`/g/1/2` → 404，`/g/1/2/3` → 200。
- `def hole(a=1, *, b)`：公布 `/hole`、`/hole/<a>/<b>`；`/hole` → 500，`/hole/2` → 404，`/hole/2/x` → 200。

## 6. 哪些请求仍能到达业务页面

“可达”需要同时满足：路径匹配某条公布规则；该规则的通配符覆盖了所有无默认值参数；回调对字符串值不抛异常。

### 6.1 纯位置参数/全部带默认值的常规函数

| 函数 | 能返回 200 的请求 |
| --- | --- |
| `a()` | `/a` |
| `b(x, y)` | `/b/<x>/<y>`（恰好两段） |
| `c(x, y=5)` | `/c/<x>`、`/c/<x>/<y>` |
| `d(x=5, y=6)` | `/d`、`/d/<x>`、`/d/<x>/<y>` |
| `opts(a=1,b=2,c=3)` | `/opts`、`/opts/<a>`、`/opts/<a>/<b>`、`/opts/<a>/<b>/<c>` |

这些情况下公布集合与可达集合一致（前提是回调内部不因字符串/默认值类型差异失败）。

### 6.2 存在“必需 keyword-only 参数”的函数

公布集合包含若干“未绑定必需参数”的短路径，它们可达路由但不可达业务代码：

| 函数 | 公布但 500 的请求 | 公布并 200 的请求 |
| --- | --- | --- |
| `kw(x=0, *, page)` | `/kw` | `/kw/<x>/<page>` |
| `g(a,b=2,*,c)` | `/g/<a>` | `/g/<a>/<b>/<c>` |
| `hole(a=1,*,b)` | `/hole` | `/hole/<a>/<b>` |
| `k1(x=1,*,y,z=2)` | `/k1` | `/k1/<x>/<y>`、`/k1/<x>/<y>/<z>` |
| `k2(x=1,*,y=2,z)` | `/k2`、`/k2/<x>` | `/k2/<x>/<y>/<z>` |
| `report__user(...)` | `/report/user/<id>`、`/report/user/<id>/<page>` | `/report/user/<id>/<page>/<per_page>/<token>` |

并且它们中间缺一级的请求（如 `/g/1/2`、`/report/user/42/3/5`、`/hole/2`）是 404，不会“自动跳过”必需参数。

### 6.3 名称带双下划线与空段的函数

| 声明 | 可达请求 | 不可达请求 |
| --- | --- | --- |
| `__index()` | `/index` | 其他 |
| `__call__(x=1)` | `/call/`、`/call//<x>` | `/call`、`/call/x` |
| `__call__()`（无参数） | `/call/` | `/call` |
| `page__(x=1)` | `/page/`、`/page//<x>` | `/page`、`/page/<x>` |
| `foo____bar()` | `/foo//bar` | `/foo/bar` |
| `__()` | `/` | `//` |
| `uni(名前=1)` | 只有 `/uni`，以及逐字为 `/uni/<名前>` 的罕见字面路径（此时 `名前` 仍取默认值） | 所有常规的 `/uni/<任意值>` 请求 |

### 6.4 冲突/遮蔽场景

| 场景 | 仍能到达的业务函数 |
| --- | --- |
| `a()`、`__a()`、`____a()` 均公布 `/a` | 只有最后注册的 `____a`（其余无 URL） |
| `a(x=1)` 与 `__a(y=1)` | `/a`、`/a/5` 均到 `__a`；`a` 不可达 |
| `stats(...extra=0)` 与 `__stats(...step=1)` | `/stats/5`、`/stats/5/6` → `__stats`；`/stats/5/6/7` → `stats` |
| 静态 `/user/me` 与动态 `/user/<id>` | `/user/me` → 静态；`/user/<其它>` → 动态（与顺序无关） |
| 包装过的回调（无显式 path） | `/orig` 匹配但 500；带参数 URL 全部 404 |
| 显式 `path=` 的包装回调 | 正常可达 |
| 带参数 lambda | 任意对应段数的 URL 都能匹配，但调用时 `TypeError: unexpected keyword argument 'lambda'` |
| 无参数 lambda | 任意单段 URL 都能匹配，调用时同样 `TypeError` |

## 7. 为什么“同一函数生成的路径集合”会与直觉不同

1. **名称替换是字面成对替换，不是语义分隔符。** 3 个下划线、4 个下划线得到的不是“更长的分隔”，而是“斜杠 + 剩余下划线 / 双斜杠”；末尾下划线还会制造尾随斜杠，和参数拼接后再变成 `//`。
2. **参数不是“可选 = 可省略”的独立开关，而是一条阶梯。** 每个带默认值的位置都会产生一个**前缀截断点**，于是 `d(x=5,y=6)` 有 3 条而不是 2 条；但它只产生“以默认值结尾”的路径，不会为必需参数生成“短路径”。
3. **yield 只在默认参数之前发生。** 必需 keyword-only 参数只被追加、不被作为截断点，所以最后一段默认参数与必需 kw-only 之间会出现**长度空洞**（`g` 的 2 级、`report__user` 的 3 级）。这不是 bug，但和“每个参数对应一级可选路径”的直觉完全相反。
4. **公布阶段和调用阶段对默认值/必需性的解读不同。** 公布阶段只检查 `p.default != p.empty`；调用阶段必须实际绑定全部必需参数。于是公布的短路径可能永远是 500 入口。
5. **公布用的是“未展开装饰器签名”。** `follow_wrapped=False` 让 `@functools.wraps` 包装器只公布无参数路径，而框架其它内省函数会展开 `__wrapped__`。
6. **候选路径之间会发生覆盖/阴影。** 静态同键后者覆盖前者且静态优先；动态同扁平模式原位替换；部分重叠按注册位置混合。于是“函数公布了哪些规则”不等于“哪些规则最终会被匹配”。
7. **URL 值永远是字符串，默认值不是。** 同一条多级路径的不同深度，参数类型可能从 `int` 变 `str`，直接改变回调是否能执行。
8. **自动路由没有名字。** `url()`/`get_url()` 无法使用；多路径同名还会让 `name` 的构建器指向最长模板。
9. **非 ASCII 参数名不会被当作通配符**，整条规则退化为字面静态路径，这是 `Router.rule_syntax` 的标识符限制而非签名逻辑本身。

## 8. 规避与实践建议

- 业务路由尽量写显式 `path=`（必要时配合 `<name:int>` 等过滤器）。显式规则不经过 `yieldroutes`，可以完全避开名称替换与阶梯推导。
- 不要把 `__` 当作目录分隔符的“高级写法”；除非确实需要空段/尾随斜杠，否则函数名保持普通标识符。
- 自动路由回调不要使用“默认参数后跟必需 keyword-only 参数”的签名；若必须使用，要么给该参数默认值，要么显式写 path 并自行绑定。
- 自动路由的函数不要用无 `__signature__` 的 `functools.wraps` 包装；改用显式 path，或设置 `__signature__`。
- 需要“默认值 + 路径值统一类型”时，使用显式路径与 `:int` 过滤器，而不是依赖默认参数。
- 为自动路由显式传 `name=` 时要小心：所有生成的规则共享同一个名字，`url()` 只会构建最长模板。

## 附录：本次验证使用的最小复现片段

```python
import importlib.util, wsgiref.util
spec = importlib.util.spec_from_file_location("bottle", "bottle.py")
bottle = importlib.util.module_from_spec(spec); spec.loader.exec_module(bottle)

def req(app, path):
    env = {}; wsgiref.util.setup_testing_defaults(env)
    env.update(REQUEST_METHOD="GET", PATH_INFO=path, QUERY_STRING="")
    status = {}
    def sr(s, h, e=None): status["s"] = s
    body = b"".join(app(env, sr))
    return status.get("s"), body

app = bottle.Bottle()
@app.route()
def report__user(user_id, page=1, per_page=10, *, token):
    return "uid=%s page=%s per=%s token=%s" % (user_id, page, per_page, token)

print([r.rule for r in app.routes])
# ['/report/user/<user_id>',
#  '/report/user/<user_id>/<page>',
#  '/report/user/<user_id>/<page>/<per_page>/<token>']

for p in ["/report/user/42", "/report/user/42/3",
          "/report/user/42/3/5", "/report/user/42/3/5/t"]:
    print(p, req(app, p)[0])
# /report/user/42      500 (缺少 token)
# /report/user/42/3    500 (缺少 token)
# /report/user/42/3/5  404
# /report/user/42/3/5/t 200
```

---

本报告由 AI 生成，作为公有领域（CC0）贡献；其中的结论基于当前仓库 `bottle.py` 的实际运行结果。若用于上游 issue/PR，请遵循仓库 `AGENTS.md`：标题加 `🤖`/`[AI]` 前缀、披露 AI 使用、人工复核并说明测试过程。
