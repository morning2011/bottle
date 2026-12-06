# Bottle 方法协商与错误语义分析

> 分析对象：Bottle `0.14-dev`（`bottle.py`），Python 3.12。
> 主题：路由如何同时处理请求方法不匹配（405）、`HEAD` 回退 `GET`、`ANY` 低优先级回退，以及为什么错误协商不能只看状态码。
> 结论均给出源码行号与实测行为；实测使用独立 WSGI environ 直接调用应用，完整测试套件 `381 passed`。

---

## 0. 结论摘要

1. **匹配优先级由两层组成**：先按“方法特异性”排序（`PROXY` > 请求方法 > `HEAD` 回退 `GET` > `ANY`），再在每个方法内部按“静态路由 > 动态路由 > 注册顺序”匹配（`bottle.py:435-445`、`bottle.py:357-360`）。
2. **`Allow` 是路由注册方法集合的结构近似，不是“这些方法一定会成功”的承诺**。它由 `Router.match` 在 404 分支之前用“纯正则匹配”计算，完全不执行通配符输入过滤器；它也永远不包含隐式 `HEAD`、`ANY`、`PROXY`，除非显式注册，也不会自动包含 `OPTIONS`（`bottle.py:447-460`）。
3. **`HEAD` 的响应体裁切发生在 WSGI 层，不在路由层**。因此 404、405、错误页、自定义错误处理器产出的主体同样会被裁掉；但 `Content-Length` 往往仍保留了“假如是 GET 时”的长度（`bottle.py:1053-1067`）。
4. **最终状态码可能不是路由的原始结论**：错误处理器可以把 405 改写成 200/404/204，把 404 改写成 410；回调也可以直接返回 `HTTPResponse(405)` 而绕过错误处理器。**同一个 405 至少有四种来源**，必须结合 `Allow`、错误处理器是否执行、主体/头部、以及是否来自挂载子应用来判断。
5. **路径存在/不存在的错误责任边界**：
   - 路径**对任何已注册方法都没有结构匹配** → 路由层负责 **404**；
   - 路径**对某些方法有结构匹配，但请求方法不在匹配链中** → 路由层负责 **405 + Allow**；
   - 路径结构匹配、路由也命中，但通配符转换失败 → 路由层负责 **400**；
   - 路由命中后的异常/状态由**回调、错误处理器、钩子、catchall**负责；
   - 挂载（mount）场景下责任会转移：WSGI 子应用完全拥有自己的 404/405，父应用错误处理器不介入；Bottle 子应用的路由被合并进父路由表，最终由父应用负责匹配与错误处理。

---

## 1. 执行链路

一次请求与“方法/错误”相关的关键路径：

```text
Bottle.wsgi (bottle.py:1053)
  └─ Bottle._handle (bottle.py:939)
       ├─ trigger_hook('before_request')            # 可抛 HTTPError(405/…)
       ├─ Router.match(environ)                     # 404 / 405 / 400 可能在此产生
       │    └─ Route.call(**args)                   # 回调执行；过滤器的 ValueError 在 getargs 中产生
       ├─ except HTTPResponse: out = E              # HTTPError/HTTPResponse 都走这里
       ├─ out.apply(response)                       # 状态/头部写入全局 response
       ├─ trigger_hook('after_request')             # 可覆盖 out
       └─ except … catchall → HTTPError(500)        # bottle.py:966-977
  └─ Bottle._cast (bottle.py:982)
       ├─ HTTPError → error_handler[code] 或默认错误页  (bottle.py:1003-1007)
       ├─ HTTPResponse → 直接输出 body，不触发错误处理器 (bottle.py:1008-1010)
       └─ 空响应 → Content-Length: 0                 (bottle.py:988-990)
  └─ HEAD / 1xx / 204 / 304 主体抑制                  (bottle.py:1058-1062)
```

`Router.match` 的退出条件是三种 `HTTPError`：

| 退出点 | 行号 | 语义 |
|---|---|---|
| `HTTPError(400, 'Path has wrong format.')` | `bottle.py:374-376` | 正则匹配成功，但通配符输入过滤器抛 `ValueError` |
| `HTTPError(405, "Method not allowed.", Allow=...)` | `bottle.py:458-460` | 路径结构存在，但请求方法不在匹配链 |
| `HTTPError(404, "Not found: …")` | `bottle.py:462-463` | 路径对所有方法都不存在 |

---

## 2. 匹配优先级

### 2.1 方法链：`PROXY` → 请求方法 →（仅 HEAD）`GET` → `ANY`

```python
# bottle.py:432-437
verb = environ['REQUEST_METHOD'].upper()
methods = ('PROXY', 'HEAD', 'GET', 'ANY') if verb == 'HEAD' else ('PROXY', verb, 'ANY')
for method in methods:
    ...
```

含义：

- **`PROXY` 永远最先尝试**，它用于 `mount()` 到普通 WSGI 应用时生成的转发路由（`bottle.py:702-709`）。这意味着一个 WSGI 挂载前缀可以在方法维度上“遮蔽”同一路径的本地精确路由：实测把纯 WSGI 子应用挂到 `/m/` 后，`GET/PUT/POST/HEAD /m/x` 全部进入子应用，父应用的同名 `GET /m/x` 不会被调用。
- **请求方法优先**：`GET` 请求**不会**尝试 `HEAD` 路由（方法链是 `PROXY, GET, ANY`），因此只注册了 `HEAD` 的路径对 `GET` 是 405；`HEAD` 请求则先试 `HEAD`，没有才退 `GET`，再退 `ANY`。
- **`ANY` 永远最后**，文档也把它描述为“低优先级兜底”（`docs/tutorial.rst:258-260`）。一旦同一路径、同一方法内存在更具体的路由，`ANY` 不会抢走它。
- 请求动词在路由侧被 `upper()` 规范化（`bottle.py:432`）；`Bottle.route()` 注册动词时也会 `upper()`（`bottle.py:883-889`）。但**直接调用 `Router.add(..., method='get')` 不会规范化**，会产生永远无法匹配、却出现在 `Allow` 里的 `get`（见 §3.3）。
- **`ValueError` 会中止整条回退链**：匹配循环里一旦某个方法块内正则命中、但 `getargs` 的输入过滤器抛 `ValueError`，`Router.match` 立即抛 400（`bottle.py:374-376`），**不会继续尝试后续方法块**。实测 `HEAD /<x:ff>` + `GET /<x>`，`HEAD /bad` 返回 400，而不是回退到能成功的 GET 路由。所以“HEAD 回退 GET”只在 HEAD 块完全正则不匹配时发生。

### 2.2 方法内部：静态 > 动态（默认模式）

```python
# bottle.py:357-360
if is_static and not self.strict_order:
    self.static.setdefault(method, {})
    self.static[method][self.build(rule)] = (target, None)
    return
```

对每个方法，`Router.match` 先查 `self.static[method]`（精确字典），再遍历 `self.dyna_regexes[method]`（组合正则）。所以：

- **同方法内，静态路由优先于动态路由**：实测先注册 `GET /<x>` 再注册 `GET /foo`，`GET /foo` 仍命中 `/foo`。
- 由于方法链在外层，**方法特异性优先于静态性**。实测：
  - `HEAD /foo`，若存在 `静态 GET /foo` 与 `动态 HEAD /<x>`，命中**动态 HEAD**；
  - `HEAD /foo`，若存在 `静态 ANY /foo` 与 `动态 GET /<x>`，命中**动态 GET**；
  - `POST /foo`，若存在 `静态 ANY /foo` 与 `动态 GET /<x>`，命中**静态 ANY**（因为 POST 链中没有 GET）。
  这对应测试 `test/test_router.py:136-156` 的 “Static ANY routes have lower priority than dynamic GET routes” 等断言。

### 2.3 动态路由顺序与“覆盖”

`Router.add` 把所有动态规则按方法追加到 `dyna_routes[method]`，并用 `_compile` 把最多 99 条规则拼成一个按顺序排列的正则（`bottle.py:405-415`）。因此**同一方法内，动态规则按注册顺序匹配，先到先得**。

同一 `(flat pattern, method)` 再次注册时，会**原位替换**旧规则而不是追加（`bottle.py:393-401`）。这解释了：

- 重复注册 `GET /d` 时，后者覆盖前者，且位置不变；
- `Bottle.mount` 到 Bottle 子应用时，子应用的路由被逐条合并进父路由器（`bottle.py:730-732`），若子路由与父路由的 `(rule, method)` 相同，**子路由会覆盖父路由**。实测父应用先注册 `GET /m/x`，再 mount 含 `GET /x` 的 Bottle 子应用后，`GET /m/x` 返回子应用内容。

### 2.4 `strict_order`

`Router(strict=True)` 会**关闭静态路由的字典捷径**，让静态路由也进入动态规则序列（`bottle.py:287-288`、`bottle.py:357`）。结果是“注册顺序”压过“静态优先”：先注册 `GET /<x>`、后注册 `GET /fixed` 时，`strict` 模式下 `GET /fixed` 命中动态路由；默认模式下命中静态路由。

### 2.5 挂载的两种形态

| 形态 | 触发条件 | 路由表示 | 优先级/责任 |
|---|---|---|---|
| Bottle 子应用挂载 | `mount()` 参数兼容 | 子路由复制进父 `Router`（`bottle.py:711-733`） | 子路由按父路由表的注册顺序竞争；同 `(rule, method)` 覆盖父路由；404/405 由**父应用**错误处理器接管 |
| 纯 WSGI 应用挂载 | 非 Bottle 或带选项 | 生成 `PROXY` 动态路由（`bottle.py:702-709`） | `PROXY` 方法链最前；子应用自己返回的 404/405 原样透传，**父错误处理器不执行** |

### 2.6 优先级总表

匹配循环是“**外层按方法链，内层先静态后动态**”（`bottle.py:437-445`）：

```text
HEAD 请求：                       非 HEAD 请求：
1. PROXY 静态                      1. PROXY 静态
2. PROXY 动态                      2. PROXY 动态
3. HEAD 静态                       3. 请求方法 静态
4. HEAD 动态                       4. 请求方法 动态
5. GET 静态                        5. ANY 静态
6. GET 动态                        6. ANY 动态
7. ANY 静态
8. ANY 动态
```

- 每个方法块内部：静态路由（`static[method]` 字典，精确匹配）一定先于该方法的动态路由；动态路由之间按注册顺序（见 §2.3）。
- **方法特异性压过静态性**：`HEAD` 的静态/动态块都排在 `GET` 块之前，`GET` 又排在 `ANY` 之前；所以“静态 `ANY`”可能输给“动态 `GET`”（§2.2 实测）。
- 对非 HEAD 请求不存在 `HEAD`/`GET` 回退块；对 HEAD 请求，`HEAD` 块整体优先于 `GET` 块，但 `HEAD 动态` 仍排在 `GET 静态` 之前。

---

## 3. 允许方法集合（`Allow`）

### 3.1 构造算法

在匹配链全部失败后，`Router.match` 才做第二次扫描（`bottle.py:447-460`）：

```python
allowed = set([])
nocheck = set(methods)                       # PROXY、请求方法、ANY（HEAD 请求还包括 HEAD、GET）
for method in set(self.static) - nocheck:   # 1) 静态路由：精确 path 比较
    if path in self.static[method]:
        allowed.add(method)
for method in set(self.dyna_regexes) - allowed - nocheck:
    for combined, rules in self.dyna_regexes[method]:  # 2) 动态路由：只跑正则
        match = combined(path)
        if match:
            allowed.add(method)
if allowed:
    allow_header = ",".join(sorted(allowed))  # 3) 字母序、逗号、无空格
    raise HTTPError(405, "Method not allowed.", Allow=allow_header)
raise HTTPError(404, ...)
```

### 3.2 语义性质

- **`Allow` 是“路径在结构上能匹配哪些已注册方法”的下界近似**，不是“请求这些方法一定能得到 2xx”的承诺。
  - 动态扫描只调用 `combined(path)`，**不调用 `getargs`**，所以通配符输入过滤器（`:int` 转换、自定义过滤器抛 `ValueError`）完全不参与。一个方法可能被列入 `Allow`，但真正以该方法请求时却返回 400。
  - 实测：路由 `/only/<x:ff>`（自定义过滤器正则 `[a-z]+`，输入过滤器在值 `bad` 上抛 `ValueError`），只注册 `GET`。`POST /only/bad` 返回 **405 Allow: GET**，而 `GET /only/bad` 返回 **400**。客户端“照 Allow 重试”可能得到 400。
- **`Allow` 不含隐式 `HEAD`**。GET-only 路径的 `POST` 实测 `Allow: GET`，而 `HEAD` 实际可用（回退 GET）。同理，`GET` 到 HEAD-only 路径得到 `Allow: HEAD`，且 `GET` 不会因“HEAD 可用”而成功。
- **`Allow` 不含 `OPTIONS`，除非显式注册**。Bottle 不自动实现 OPTIONS 协商；GET-only 路径的 `OPTIONS` 实测为 405 `Allow: GET`。若同时注册 `OPTIONS` 与 `GET`，`POST` 得到 `Allow: GET,OPTIONS`。
- **`ANY` / `PROXY` 永不出现在 `Allow`**：它们被 `nocheck` 排除。逻辑上也合理——因为如果它们的正则能匹配该路径，请求在匹配链里就已经命中，不会走到 405。**`ANY` 不出现在 `Allow`，不代表路径不存在。**
- **`Allow` 的格式**是 `sorted()` 后的方法名，逗号分隔且无空格（如 `HEAD,OPTIONS,POST,PUT`、`CONNECT,GET,OPTIONS,PATCH,TRACE`）。
- **`Allow` 依赖状态码存活**。`BaseResponse.bad_headers` 会在 304 时移除 `Allow`；204 只移除 `Content-Type`/`Content-Length`，实测 204 可保留 `Allow`（`bottle.py:1601-1608`、`bottle.py:1731-1745`）。因此“有 405 就应有 Allow”在错误处理器改写成其他状态码后不再成立。

### 3.3 边界与陷阱

1. **方法名大小写**：`Bottle.route()` 会 `upper()`，但 `Router.add` 不会。直接注册 `Router.add('/x', 'get', ...)` 后，`GET /x` 得到 **405 Allow: `get`**（小写），且该路由永远无法被正常请求命中。
2. **HEAD 请求的扫描排除项更多**：`nocheck` 含 `HEAD` 与 `GET`（`bottle.py:435,449`），因为它们已经在匹配链中被尝试过。因此 HEAD 请求产生的 405 不会把这两个方法写进 `Allow`。注意这一条在大多数路由表中几乎不可观测：若路径存在 GET/HEAD 路由，HEAD 请求通常已经成功，不会进入 405 分支。
3. **尾斜杠/大小写路径区分**：`GET /x`（POST-only）返回 405 `Allow: POST`；`GET /x/` 与 `GET /X` 返回 404。`Allow` 只对**完全相同**的 `PATH_INFO` 有效。
4. **静态扫描与动态扫描都只看“路径”，不看“注册目标是否可调用”**。回调本身的问题（例如只在执行时抛异常）属于 §6 的后续责任层。

### 3.4 实测摘录

| 路由注册 | 请求 | 结果 | `Allow` |
|---|---|---|---|
| `GET /g` | POST/PUT/OPTIONS/DELETE `/g` | 405 | `GET` |
| `GET /g` | HEAD `/g` | 200 | —（回退成功，不产生 405） |
| `HEAD /h` | GET `/h` | 405 | `HEAD` |
| `POST /m` | GET `/m` | 405 | `POST` |
| `GET,PATCH,OPTIONS,CONNECT,TRACE /m` | POST `/m` | 405 | `CONNECT,GET,OPTIONS,PATCH,TRACE`（`sorted()` 字母序） |
| `POST /x` + `PUT /<y>` | GET `/x` | 405 | `POST,PUT` |
| `GET /<x:ff>`（过滤值失败） | POST `/only/bad` | 405 | `GET`（但 GET 会 400） |
| 仅 `ANY /a` | 任意动词 `/a` | 200 | —（`ANY` 不会出现在 405） |

---

## 4. `HEAD` 响应体

### 4.1 路由层：HEAD 是“回退”，不是“等价 GET”

`HEAD` 请求先找显式 `HEAD` 路由，再找 `GET`，再找 `ANY`（`bottle.py:435`）。于是：

- 显式 `HEAD` 与 `GET` 可以返回**不同内容/长度**。实测同一路径注册 `GET → "0123456789"`、`HEAD → "12345"` 时，`HEAD` 响应 `Content-Length: 5`，`GET` 为 10。
- `GET` 路由回调在 `HEAD` 回退时**会被真实执行**（包括副作用、日志、计数），只是最终主体被裁掉。实测三次请求（GET、HEAD、HEAD）回调观察到的方法序列为 `GET, HEAD, HEAD`。
- 回退发生在**方法维度**，因此 `HEAD` 回退的 `GET` 路由也可能被其他方法遮蔽：
  - `静态 GET /foo` + `动态 HEAD /<x>` → `HEAD /foo` 走 HEAD 分支；
  - `动态 GET /<x>` + `静态 ANY /foo` → `HEAD /foo` 走 GET 分支（GET 方法级优先于 ANY）。
- `GET` 请求不会反向回退到 `HEAD`；`HEAD`-only 资源对 GET 是 405。

### 4.2 WSGI 层：无条件裁切

```python
# bottle.py:1058-1062
if response._status[0] in (100, 101, 204, 304) \
   or environ['REQUEST_METHOD'] == 'HEAD':
    if hasattr(out, 'close'): out.close()
    out = []
start_response(response.status_line, response.headerlist, exc_info)  # 头部照常发送
```

关键点：

1. **裁切针对所有来源的响应**：正常 200、404 错误页、405 错误页、自定义错误处理器返回的页面、回调返回的 `HTTPResponse`，只要请求是 HEAD，主体全部变空。
2. **头部保留**：`Content-Length` 通常保留“假如是 GET 时”的值。实测 GET-only `POST /p` 的 405 错误页 `Content-Length: 727`，`HEAD /p` 同样 727 但主体为 0；这符合 HEAD 语义（头应与 GET 一致）。
3. **1xx / 204 / 304 与请求方法无关地裁切**；304 还会经 `bad_headers` 移除 `Allow`、`Content-Length` 等（`bottle.py:1601-1608`）。
4. **没有自动 Content-Length 的情况**：流式/迭代器/文件对象响应在裁切前没有设置 CL，`HEAD` 响应就没有 CL（实测生成器响应 GET/HEAD 均无 CL）。`static_file` 则会显式设置为文件大小（`bottle.py:2797-2798`），`HEAD /f` 得到 CL=10、主体 0；Range 请求下 `HEAD` 也得到 206 与 `Content-Length: 3`、主体 0。
5. **错误页与自定义处理器同样被裁切**：`HEAD /p`（POST-only）得到 405 + `Allow: POST` + CL=727 + 空主体；自定义 405 处理器返回字符串时，`HEAD` 仍是 405 + CL=10 + 空主体。

### 4.3 大小写不一致（一个真实的可协商性缺陷）

- `Router.match` 用 `environ['REQUEST_METHOD'].upper()`；
- `wsgi` 的裁切判断却是原文比较 `environ['REQUEST_METHOD'] == 'HEAD'`（`bottle.py:1060`）。

因此 `REQUEST_METHOD = 'head'` 或 `'Head'` 时：路由回退照常工作（GET 路由可命中），但**主体不会被裁切**。实测 `'head' /g` 返回 `BODY`（长度 4）；`'HEAD' /g` 返回空主体。这意味着“HEAD 响应体为空”不能仅凭路由/方法看，必须看 WSGI 层是否真的识别为 HEAD。

---

## 5. 最终响应为何不能只看状态码

### 5.1 同一个 405 的四种来源

| 来源 | 生成方式 | `Allow` | 是否执行 `error_handler[405]` | 可否被处理器改写 |
|---|---|---|---|---|
| A. 路由器 | `Router.match` 抛 `HTTPError(405, Allow=...)` | 有，路由器计算 | 是 | 是 |
| B. 回调抛 `HTTPError(405, ...)` | 路由命中后抛 | 仅当显式传入（如 `Allow='PATCH'`） | 是 | 是 |
| C. 回调返回/抛 `HTTPResponse(405)` | 路由命中后返回 | 仅当显式设置；**不触发处理器** | 否（`HTTPResponse` 明确绕过，`bottle.py:1901-1907`） | 否 |
| D. 挂载的 WSGI 子应用 | 子应用自由返回 | 子应用自己的 | 否（父处理器不执行） | 父应用不能改写 |
| E. `before_request` / `after_request` 钩子抛 `HTTPError(405)` | 钩子阶段 | 仅当显式传入 | 是 | 是 |

实测：

- A：POST-only 路径 → 405 `Allow: POST`，默认错误页；
- B：回调抛 `HTTPError(405, 'err405', Allow='PATCH')` → 405 `Allow: PATCH`，默认错误页（处理器可介入）；
- C：回调返回 `HTTPResponse('manual', status=405)` → 405、**无 Allow**、body=`manual`，无错误页；
- D：WSGI 子应用返回 405 `Allow: DELETE` → 父层原样透传，父应用注册的 405 处理器不执行；
- E：`after_request` 抛 405 → 405 `Allow: GET` + 错误页。

### 5.2 错误处理器会改写状态码

`_cast` 对 `HTTPError` 先 `apply(response)`，再查 `error_handler[status]`，并把处理器返回值继续 `_cast`（`bottle.py:1003-1007`）。因此：

- 405 → 200：自定义 405 处理器返回 200 的 `HTTPResponse`，最终为 200，`Allow` 取决于新响应是否显式携带。
- 405 → 404：处理器返回 `HTTPError(404, 'flipped')`，最终 404，原 `Allow` 随着 `apply` 覆盖头部而丢失。
- 404 → 410：处理器返回 `HTTPResponse(status=410)`，最终 410。
- 404 → 200：HEAD/GET 都得到 200，主体按新响应输出（HEAD 仍裁切）。
- 处理器返回 `None`：状态与 `Allow` 保留，`Content-Length: 0`（`bottle.py:988-990`）。
- 处理器返回不支持的类型（如 float）：`_cast` 抛 500，最终 500（`bottle.py:1045-1048`）。
- 处理器返回**同码 `HTTPError(405)`**：`_cast` 递归调用自身，形成无限递归；`catchall=False` 实测 `RecursionError`，`catchall=True` 最终变成 500（`bottle.py:1007`、`bottle.py:966-977`）。
- 处理器返回**同码 `HTTPError(404)` 也会同样递归**（返回会被再次分派；抛出则离开 `_cast`，是否 500 取决于 catchall）。
- 处理器中可读取原错误：`error.get_header('Allow')` 实测为 `GET`，因此“由谁生成 405”可由处理器内省，但客户端只能看到最终头。

### 5.3 `HTTPResponse` 与 `HTTPError` 的处置差异

| 类型 | 是否触发错误处理器 | body 来源 | 典型用途 |
|---|---|---|---|
| `HTTPResponse(status=405)` | 否 | 自定义 body/空 | 业务层直接表达“我拒绝”，不想要错误页 |
| `HTTPError(405)` | 是 | 默认错误页或处理器输出 | 希望统一错误页/协商 |

两者都继承 `HTTPResponse`，`_handle` 的 `except HTTPResponse` 与 finally 的 `out.apply(response)` 对二者相同（`bottle.py:956-960`），差异只在 `_cast` 的分派（`bottle.py:1003-1010`）。因此**仅看 405 状态码无法判断 Allow 是否由路由器生成、也无法判断错误页是否可被应用统一处理**。

### 5.4 头部策略也会“藏掉”证据

- 304 移除 `Allow`（`bad_headers[304]`），因此一个由 304 改写而来的响应即使源于 405 也不再有 Allow。
- 204 不移除 `Allow`，但移除 `Content-Type`/`Content-Length`；实测 405→204 的 `Allow: GET` 仍存在。
- HEAD 裁切不移除头部，因此 HEAD 下的 405 仍可能带 `Allow` 与完整 CL。
- 空响应自动加 `Content-Length: 0`（`bottle.py:988-990`）。

### 5.5 综合判定公式

```text
最终响应(状态, Allow, 头部, 主体)
  = 路由匹配（方法链 × 静态/动态 × 注册顺序）
  ⊕ 错误来源（router 404/405/400 | 回调 HTTPError/HTTPResponse | 钩子 | catchall | 挂载子应用）
  ⊕ 错误处理器变换（返回值类型、显式/隐式状态与 Allow）
  ⊕ Response 头策略（bad_headers、Content-Length、默认 Content-Type）
  ⊕ WSGI 主体抑制（1xx/204/304/HEAD，且 HEAD 判断大小写敏感）
```

任一项都可能让“状态码”与“路由结论”不一致：

- 看到 405 不等于“路径存在但方法不允许”：业务回调可返回 405；
- 看到 404 不等于“路径不存在”：错误处理器可把 404 改写成 200/410；
- 看到 405 但**没有** Allow，可能是 `HTTPResponse(405)` 或子应用返回；
- 看到 200 且主体为空，可能是 HEAD、204、304、空回调；
- 看到 200 且主体非空，也可能来自 HEAD 回退在大小写不一致下的漏裁切。

---

## 6. 路径存在/不存在时的错误责任边界

### 6.1 路由层的判定顺序（谁负责什么）

```text
Router.match(environ)
  1. 按方法链尝试 match：
     命中 → 返回 (target, args)，交给 Route.call；此后路由层不再负责
     未命中（正则命中但 getargs 过滤器抛 ValueError）
          → 400 "Path has wrong format."（客户端输入责任）
  2. 全链未命中 → 结构扫描：
     allowed 非空 → 405 + Allow（“路径存在、方法不允许”的服务器方法责任）
     allowed 为空 → 404（“路径不存在”的资源责任）
```

三个边界的准确含义：

- **404 的“不存在”是“对当前 Router 注册的所有方法（除 nocheck 外）都没有结构匹配”**，不是“服务器上不存在任何资源”。`ANY` / `PROXY` 路由会扩大“存在”的范围；例如只注册 `ANY /a` 时，任意动词都 200，永远不会产生该路径的 404/405。
- **405 的“存在”是“至少一个非 nocheck 方法的纯正则能匹配该路径”**，不看过滤器转换、不看回调是否可用、不看最终是否能 2xx。所以 405 的 `Allow` 对客户端只是“可尝试集合”的近似。
- **400 发生在“正则已匹配、但值转换失败”**，例如 `/obj/<i:int>` 对 `abc` 其实连正则都不匹配，所以是 404；而自定义过滤器先匹配 `[a-z]+` 再在输入转换抛 `ValueError` 才是 400。400 既不是路径不存在，也不是方法不允许。

### 6.2 判定决策表

| 路径结构 | 请求方法与匹配链 | 判定者 | 结果 | `Allow` | 责任归属 |
|---|---|---|---|---|---|
| 无任何方法结构匹配 | 任意 | `Router.match` | 404 | 无 | 资源路径责任（应用路由表） |
| 某方法结构匹配 | 方法不在 `PROXY,verb,ANY`（HEAD 另含 HEAD/GET） | `Router.match` | 405 | 计算所得 | 服务器方法责任（路由表） |
| 匹配链中的路由正则命中 | `getargs` 转换抛 `ValueError` | `Router.match` | 400 | 无 | 客户端路径参数责任 |
| 命中路由 | 回调正常 | `Route.call` | 回调决定 | 回调决定 | 回调/业务责任 |
| 命中路由 | 回调抛 `HTTPError` | `_cast` + error_handler | 原码或被改写 | 显式才有 | 错误处理器最终责任 |
| 命中路由 | 回调返回 `HTTPResponse` | `_cast` | 原码 | 显式才有 | 回调最终责任（绕过处理器） |
| 命中路由 | before/after 钩子抛 `HTTPError` | `_handle`/`_cast` | 原码或被改写 | 显式才有 | 钩子 + 错误处理器 |
| 任意 | 未捕获异常 | catchall | 500 | 无 | 应用全局兜底 |
| 挂载纯 WSGI 子应用前缀内 | 任意 | 子应用 | 子应用状态/头 | 子应用决定 | 子应用完全责任；父处理器不介入 |
| 挂载 Bottle 子应用前缀内 | 任意 | 父 `Router`（子路由已合并） | 父决定；错误处理父应用 | 父决定 | 父应用负责匹配与错误处理；`request.app` 为父、`route.app` 为子 |

### 6.3 责任“移交点”与不可观测性

- **路由层责任在 `Router.match` 返回/抛出的瞬间结束**。一旦返回 `(target, args)`，404/405 的语义已确定；后续任何状态码变化都由回调或错误处理器负责。
- **`HTTPError` 是路由/回调向错误处理器“移交责任”的载体**；`Allow` 是该载体的一部分。回调抛 `HTTPError(405, ..., Allow='PATCH')` 时，Allow 的责任在回调，不在路由器。
- **`HTTPResponse` 是回调“保留最终责任”的载体**，它绕过错误处理器；因此看到 405 时不能假设有统一错误页或 Allow。
- **挂载决定责任域**：纯 WSGI 子应用是责任孤岛（父应用无法改写其 404/405，也不执行父错误处理器）；Bottle 子应用被合并后，父应用成为匹配与错误处理的唯一责任方（实测父 404/405 处理器接管合并后的子路由）。
- **错误处理器是最终责任方**：它可以把“路径不存在（404）”改写成“业务响应（200/410）”，也可以把“方法不允许（405）”改写成 200。客户端最终看到的状态码不再证明路由层的原始判定。
- **HEAD 的主体责任在 WSGI 层**：路由层只决定“命中哪个回调”，WSGI 层决定“是否输出主体”。大小写不一致让这两个责任层对同一个请求得出不同结论。

---

## 7. 实测矩阵（节选）

以下均通过直接构造 WSGI environ 调用 `Bottle` 实例得到；完整测试 `python3 -m pytest test/ -q` 为 `381 passed`。

| # | 场景 | 请求 | 实测结果 |
|---|---|---|---|
| 1 | 仅 `GET /g` | `HEAD /g` | 200，CL=4，body 空 |
| 2 | 仅 `GET /g` | `POST /g` | 405，`Allow: GET` |
| 3 | 仅 `GET /g` | `OPTIONS /g` | 405，`Allow: GET`（无自动 OPTIONS） |
| 4 | 仅 `HEAD /h` | `GET /h` | 405，`Allow: HEAD` |
| 5 | `ANY /a` | `DELETE/POST/OPTIONS /a` | 200 `any` |
| 6 | `ANY /a` 后注册 `GET`、`POST` | `GET/POST/DELETE /a` | `get`/`post`/`any`（ANY 仍兜底） |
| 7 | 静态 GET `/foo` + 动态 HEAD + 动态 GET | `HEAD /foo` | 命中动态 HEAD（CL=12） |
| 8 | 静态 ANY `/foo` + 动态 GET `/<x>` | `GET /foo` / `POST /foo` | 动态 GET / 静态 ANY |
| 9 | 静态 GET 与动态 GET 同方法 | `GET /foo` | 静态 GET |
| 10 | `Router(strict=True)`，动态先注册 | `GET /fixed` | 动态路由 |
| 11 | 仅 `POST /p` | `HEAD /p` | 405 `Allow: POST`，CL=727，body 空 |
| 12 | 仅 `POST /p` | `GET /p` | 405 `Allow: POST`，body=错误页 |
| 13 | 405 自定义处理器返回 `HTTPResponse(status=200)` | `POST /g` | 200，`Allow` 取决于新响应 |
| 14 | 404 自定义处理器返回 `HTTPResponse(status=410)` | `GET /nope` | 410 |
| 15 | 回调返回 `HTTPResponse('manual', status=405)` | `GET /r` | 405，无 Allow，无错误页 |
| 16 | 回调抛 `HTTPError(405, Allow='PATCH')` | `GET /r` | 405，`Allow: PATCH`，默认错误页 |
| 17 | WSGI mount 子应用返回 405 `Allow: DELETE` | `GET /w/x` | 405，`Allow: DELETE`，父处理器不执行 |
| 18 | Bottle mount 子路由 + 父 404/405 处理器 | `PUT /m/x` | 405，`Allow: GET`，父 405 处理器执行 |
| 19 | Bottle mount 子路由与父路由同规则 | `GET /m/x` | 子路由内容（合并时覆盖父路由） |
| 20 | 过滤器在 `bad` 上抛 `ValueError`，路由仅 GET | `POST /only/bad` | 405 `Allow: GET`（结构扫描忽略过滤器） |
| 21 | 同上 | `GET /only/bad` | 400 |
| 22 | 同上但 GET+HEAD 均有该过滤器 | `HEAD /bad` | 400（HEAD 分支转换失败，不再回退 GET） |
| 23 | 仅 GET 路径，请求动词 `head` | `'head' /g` | 200 且 body=`BODY`（WSGI 未裁切） |
| 24 | 仅 GET 路径，请求动词 `HEAD` | `'HEAD' /g` | 200，body 空 |
| 25 | 405 处理器返回同码 `HTTPError(405)` | 任意 | `catchall=False` → `RecursionError`；`catchall=True` → 500 |
| 26 | 405 处理器返回 `HTTPResponse(204, Allow='GET')` | `POST /g` | 204，`Allow: GET` 保留 |
| 27 | GET 路由返回 `HTTPResponse(status=304, Allow=...)` | `GET /s` | 304，Allow/CL 被 `bad_headers` 移除 |
| 28 | `Router.add('/x', 'get', ...)`（直接注册小写方法） | `GET /x` | 405，`Allow: get` |
| 29 | 路由 `/obj/<i:int>` 仅 POST | `GET/POST /obj/abc` | 404（正则本身不匹配） |
| 30 | 路由 `/x` 仅 POST | `GET /x/`、`GET /X` | 404（路径不完全一致） |

---

## 8. 工程含义与可选改进

1. **诊断 405 应采集 `(status, Allow, 响应头, 响应体长度, 请求方法原文)`**，而不是只看 status。至少区分“路由器 405”“回调 `HTTPError` 405”“回调 `HTTPResponse` 405”“子应用 405”。
2. **需要 RFC 友好 `Allow` 时**：
   - 由路由器生成的 405 已带 Allow；凡由回调返回/抛出 405，应显式提供 Allow（`HTTPError(405, ..., Allow='GET,HEAD')`）。
   - 若希望 Allow 反映“有效可用方法”，GET 路由应把隐式 HEAD 一并声明；否则应理解当前 Allow 只是“显式注册集合”。
   - Bottle 不自动处理 OPTIONS；如需 CORS/OPTIONS 协商，需显式注册或用钩子。
3. **避免在 405 错误处理器中返回同码 `HTTPError(405)`**（会递归至 500/`RecursionError`）；返回 `HTTPResponse` 或普通主体更安全，并显式重建 Allow。
4. **修正 HEAD 大小写边界**：`wsgi` 的裁切判断应复用 `request.method`（其实现会 `upper()`，`bottle.py:1149-1152`），与 `Router.match` 的 `upper()` 保持一致；否则 `head`/`Head` 会泄露本应裁掉的主体。
5. **让 405 的“存在性”与执行语义一致**：若希望 Allow 不出现“跟着重试会 400”的方法，可在结构扫描时执行 `getargs` 的转换（或至少捕获转换失败），把转换失败的方法从 Allow 中剔除。当前实现明确选择“只看正则”，这是性能/语义取舍，需在文档中显式说明。
6. **梳理挂载语义**：WSGI 挂载与 Bottle 挂载在错误责任上完全不同（前者的 404/405 不经过父错误处理器；后者路由合并后由父应用负责）。应用若同时使用两种挂载，应避免依赖统一的 405 页面/Allow 策略。

---

## 9. 关键源码位置索引

| 主题 | 位置 |
|---|---|
| 方法链 `PROXY, HEAD, GET, ANY` | `bottle.py:435` |
| 匹配循环（静态→动态） | `bottle.py:437-445` |
| 405 `Allow` 计算与抛出 | `bottle.py:447-460` |
| 404 抛出 | `bottle.py:462-463` |
| `getargs` 过滤器 `ValueError` → 400 | `bottle.py:370-379` |
| 静态路由快捷表 | `bottle.py:357-360` |
| 动态规则追加/覆盖 | `bottle.py:393-403` |
| 动态组合正则编译 | `bottle.py:405-415` |
| `strict_order` | `bottle.py:280-288`、`bottle.py:357` |
| `Router.add` 方法名不规范化 | `bottle.py:329` |
| `Bottle.route` 动词 `upper()` | `bottle.py:883-889` |
| `Bottle._handle` 路由/异常/钩子 | `bottle.py:939-978` |
| `_cast` 错误处理器分派 | `bottle.py:1003-1010` |
| `wsgi` HEAD/1xx/204/304 主体裁切 | `bottle.py:1053-1067` |
| `Response.bad_headers`（304 移除 Allow） | `bottle.py:1601-1608` |
| `Response.headerlist` 头过滤 | `bottle.py:1731-1745` |
| `HTTPResponse` 绕过错误处理器 | `bottle.py:1901-1910` |
| `HTTPError` 语义 | `bottle.py:1920-1932` |
| `error()` 注册 | `bottle.py:914-934` |
| 默认错误页 | `bottle.py:936-937` |
| WSGI mount → `PROXY` 路由 | `bottle.py:675-709` |
| Bottle mount → 路由合并 | `bottle.py:711-733` |
| `static_file` 的 HEAD 处理 | `bottle.py:2820` |
| `request.method` 大写化 | `bottle.py:1149-1152` |
| HEAD/GET/ANY 文档说明 | `docs/tutorial.rst:254-260` |
| HEAD/GET 相关测试 | `test/test_wsgi.py:26-39`、`test/test_wsgi.py:72-86`、`test/test_wsgi.py:281-293` |
| 路由优先级测试 | `test/test_router.py:136-156` |

---

*本文件由 AI 代理（Claude Code）生成，作为公有领域（public domain / CC0）贡献；分析基于当前工作树 `bottle.py`（0.14-dev）与实测行为。*
