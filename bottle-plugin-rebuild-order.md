# Bottle 插件链重建顺序分析：回调包装与已注册路由的连接

- 分析对象：`bottle.py`（单文件实现，版本 `0.14-dev`，仓库 HEAD `4bf4816`）
- 主题：应用级 `install`、路由级 `skip`/`apply`、同名插件重装后对**既有路由**的影响
- 验证方式：源码追踪 + 独立 WSGI 脚本实测（脚本位于仓库外 `/tmp/bottle-analysis/`，以 `python3 -I` 运行）+ 仓库自带 `test/test_plugins.py`（20 项全部通过）

## 一句话结论

Bottle **不为路由保存已包装的插件链快照**。路由注册时，`Router` 直接持有 `Route` 对象本身；请求时 `Route.call` 这个 `cached_property` 惰性调用 `Route._make_callback()`，而后者每次重建都通过 `Route.app` 反向读取**当前**的 `app.plugins` 与路由自己的 `route.plugins / route.skiplist`。`install()` / `uninstall()` / `reset()` 唯一需要做的关键动作，就是把所有（或指定）`Route` 上缓存的 `call` 从 `route.__dict__` 中弹掉。因此同名插件重装后，**已经注册并服务过的旧路由会在下一次请求时用新插件清单重建包装链**；路由表本身和回调对象都不需要重新注册。顺序不是按"路由年龄"或"插件对象身份"记忆的，而是每次重建时由 `app.plugins + route.plugins` 的列表顺序经 `reversed()` 折叠推导出来的——未改动插件的相对次序保持不变，而同名重装的新实例作为列表尾部的新条目，会在运行时洋葱顺序中落到最新安装的位置。

---

## 1. 三个核心问题的直接回答

### 1.1 插件链重建如何连接"回调包装"与"已注册路由"？

连接点是同一个 `Route` 对象被三处共享：

1. `Bottle.route()` 装饰器构造 `Route(self, rule, verb, callback, plugins=..., skiplist=..., **config)`，然后调用 `Bottle.add_route(route)`（`bottle.py:885-889`）。
2. `Bottle.add_route()` 同时把它放入 `self.routes` 列表并注册进路由器：`self.routes.append(route)` + `self.router.add(route.rule, route.method, route, name=route.name)`（`bottle.py:836-841`）。`Router.add` 把 **`Route` 对象本身作为 `target`** 存进静态表 `self.static[method][rule] = (target, None)`（`bottle.py:357-360`）或动态路由元组 `(rule, flatpat, target, getargs)`（`bottle.py:391-401`）。
3. 请求分发时 `Bottle._handle()` 调用 `self.router.match(environ)`，返回的 `target` 就是当初注册的那个 `Route`（`bottle.py:951`；`Router.match` 在 `bottle.py:440` 与 `bottle.py:444-445` 原样返回 target），随后执行 `out = route.call(**args)`（`bottle.py:955`）。

`Route.call` 是自定义 `cached_property`（`bottle.py:194-206`、`496-500`）：首次访问时计算 `self._make_callback()` 并把结果写回 `route.__dict__['call']`，之后所有请求直接复用同一个包装后的可调用对象。`Route.reset()` 只做一件事：`self.__dict__.pop('call', None)`（`bottle.py:502-505`）。

而 `Route._make_callback()`（`bottle.py:522-531`）从**原始回调** `self.callback` 出发，逐个叠加 `Route.all_plugins()` 产出的插件包装：

```python
def _make_callback(self):
    callback = self.callback
    for plugin in self.all_plugins():
        if hasattr(plugin, 'apply'):
            callback = plugin.apply(callback, self)
        else:
            callback = plugin(callback)
        if callback is not self.callback:
            update_wrapper(callback, self.callback)
    return callback
```

`Route.all_plugins()`（`bottle.py:511-520`）是整条链的"当前清单"来源：

```python
def all_plugins(self):
    unique = set()
    for p in reversed(self.app.plugins + self.plugins):
        if True in self.skiplist: break
        name = getattr(p, 'name', False)
        if name and (name in self.skiplist or name in unique): continue
        if p in self.skiplist or type(p) in self.skiplist: continue
        if name: unique.add(name)
        yield p
```

注意 `self.app.plugins` 是应用级插件列表（构造时先装入核心插件 `JSONPlugin(name='json')`、`TemplatePlugin(name='template')`，见 `bottle.py:624-627`），`self.plugins` 是该路由 `apply=[...]` 传入的路由级插件列表（`bottle.py:876, 887`）。这里**没有任何快照**：每次重建都实时读取这两个列表以及 `route.skiplist`。`Route.app` 反向引用（`bottle.py:477`）就是"已注册路由"连回"应用当前插件链"的枢纽。

### 1.2 新旧插件何时生效？

失效是**同步、全量**的；重建是**惰性、按请求**的：

- `Bottle.install(plugin)`（`bottle.py:774-784`）依次执行：`plugin.setup(self)`（若有）→ 校验可调用/`apply` → `self.plugins.append(plugin)` → **`self.reset()`** → 返回插件。
- `Bottle.uninstall(plugin)`（`bottle.py:786-799`）倒序扫描，按实例 / 类型 / `name` 属性 / `True` 全量匹配，逐项 `del self.plugins[i]` 并调用 `plugin.close()`，只要有移除就调用 `self.reset()`。
- `Bottle.reset(route=None)`（`bottle.py:801-813`）对 `self.routes` 中**全部**路由（或指定的单个 `Route`/索引）调用 `route.reset()` 弹出缓存；若全局 `DEBUG` 为真，还会立刻 `route.prepare()` 强制重建；最后触发 `app_reset` 钩子。

因此在 `app.install()` / `app.uninstall()` 返回的那一刻：

- 所有既有路由（无论是否被请求过、是否已缓存）的 `call` 缓存都已失效，不存在"部分路由仍挂旧链"的窗口；
- 但新插件的 `apply()` 通常**尚未被调用**——链要等下一次请求访问 `route.call` 时才真正重建（文档 `docs/plugins/index.rst:72` 明确："They are applied on-demand, that is, as soon as the route is requested for the first time. Each time the list of plugins changes, the route cache is flushed and all plugins need to be re-applied."）；
- 在 `DEBUG=True` 下，`reset()` 会在安装/卸载当场 `prepare()` 全部路由，包装期异常会在变更 API 调用处立即暴露；路由注册时 `add_route()` 也会立即 `prepare()`（`bottle.py:841`）。
- 已经在某次请求执行栈中、持有旧包装链的调用会把旧链跑完（Python 栈上保留着旧 wrapper）；单线程 WSGI 服务下这个窗口只存在于请求之间。卸载时 `close()` 会立即作用于被移除的插件对象，若其释放共享资源，需要留意仍在途的旧链请求。

实测时间线（脚本 `verify_rebuild.py` 场景 2）：

| 时刻 | 操作 | 观测 |
|---|---|---|
| T1 | `@app.route('/existing')` 注册既有路由 | Router target `is r_existing` 为 `True`；`call` 无缓存 |
| T2 | 首次请求 `/existing` | 返回 `existing-body`；`'call' in r.__dict__ == True`，旧链对象 id 记录 |
| T3 | `app.install(V1(name='trace'))` | `V1.setup_n == 1`；安装后 `'call' not in r.__dict__ == True`（缓存已弹） |
| T4 | 再次请求 `/existing` | 返回 `existing-body<V1>`；`route.call` 是**新对象**；`all_plugins()` 中 Trace 插件仅 `['V1']` |
| T5 | 注册 `/later`（安装之后的新路由）并请求 | 同样得到 `later-body<V1>` |
| T6 | 不卸载，直接 `app.install(V2(name='trace'))` 同名重装 | `app.plugins` 中 `[V1, V2]` 并存；两条路由缓存都被清空；`V1.close_n == 0` |
| T7 | 请求 `/existing`（重装前的既有路由） | 返回 `existing-body<V2>`，链中仅 `['V2']`——**同名新插件影响了既有路由，旧实例被去重遮蔽** |
| T8 | `app.uninstall('trace')` | 按名匹配**同时移除 V2、V1**（倒序 `['V2','V1']`），两者 `close()` 各一次，随后再次 reset |

### 1.3 顺序如何保持？

顺序**只由列表位置 + 折叠方向**决定，不随重建历史漂移：

- 有效运行时进入顺序（洋葱由外向内）等于 `app.plugins` 的列表顺序（核心插件在前，用户插件按 `install` 调用先后）**再接**路由级 `self.plugins`（即 `route(apply=[...])` 列表的书写顺序），最后才是原始回调。
- 代码之所以用 `reversed(...)` 迭代，是因为 `_make_callback` 的折叠是"后迭代到的插件包在更外层"：设产出序列为 `P0, P1, ..., Pn`，则最终 `route.call = Pn.apply(...P1.apply(P0.apply(raw))...)`，`Pn` 最外层、最先收到请求。`reversed` 正好把列表正序翻译成运行时外→内顺序。这与文档 `docs/plugins/index.rst:58` 的表述一致："If there are multiple plugins, they are applied in the same order the were installed."
- 同一次折叠中，返回值路径（后处理）顺序与进入顺序相反；每个插件对返回值的加工按"最内层先加工"生效。
- 过滤（skip/去重）只删除元素、不改变存活元素的相对次序。

实测事件序列（`verify_rebuild.py` 场景 1，插件在 `apply` 包装的 `wrapper` 中记录 enter/exit，并给字符串返回值追加 `<标签>`）：

```
GET /ordered  (app 级 G1、G2 按序安装；路由 apply=[L1, L2])
body          : handler<L2-apply#2><L1-apply#1><G2-install#2><G1-install#1>
runtime events:
    ENTER G1-install#1
    ENTER G2-install#2
    ENTER L1-apply#1
    ENTER L2-apply#2
    EXIT  L2-apply#2
    EXIT  L1-apply#1
    EXIT  G2-install#2
    EXIT  G1-install#1
```

这与仓库测试 `test/test_plugins.py:90-101`（`test_plugin_oder`）的断言完全吻合：

```python
self.assertBody('plugin;global-2;global-1', '/a')
self.assertBody('plugin;local-2;local-1;global-2;global-1', '/b')
```

即：应用级插件按安装先后在请求进入时依次执行（G1 外层、G2 内层），路由级 `apply` 插件位于应用级插件**内侧、紧贴原始回调**（文档 `docs/plugins/index.rst:88`："Route-level plugins are applied first (before application-wide plugins)"——指构造折叠时先包裹原始回调、处于最内层）。

**同名重装带来的顺序位移（容易被忽略的关键点）**：名称去重发生在 `reversed` 遍历中，同名时**先遍历到的（= 列表中更靠后、更晚安装的实例）胜出**并加入 `unique`，更早的同名实例在后续遍历中被 `name in unique` 丢弃（`docs/changelog.rst:178` 自 0.10 起明确："Plugin names are considered unique now. The topmost plugin with a given name on a given route is installed, all other plugins with the same name are silently ignored."）。因此"同名重装"在顺序上不是原位替换：

实测 `verify_order_shift.py`（链路中依次为 `G1`、`AuthV1(name='auth')`、`G2`）：

```
重装前运行时进入顺序 : ['enter G1', 'enter AuthV1', 'enter G2']
                      构造产出序列   : ['G2', 'AuthV1', 'G1']

不卸载直接 install(AuthV2, name='auth') 后：
  app.plugins = [JSONPlugin, TemplatePlugin, G1, AuthV1, G2, AuthV2]
  运行时进入顺序 : ['enter G1', 'enter G2', 'enter AuthV2']   # 新实例移到尾部
  构造产出序列   : ['AuthV2', 'G2', 'G1']                      # AuthV1 被去重遮蔽

先 uninstall('auth') 再 install(AuthV3)：
  app.plugins = [JSONPlugin, TemplatePlugin, G1, G2, AuthV3]
  运行时进入顺序 : ['enter G1', 'enter G2', 'enter AuthV3']   # 同样落到最新位置

直接改列表槽位 app.plugins[i] = AuthV4 并 app.reset(route)：
  运行时进入顺序 : ['enter G1', 'enter G2', 'enter AuthV4']   # 占据该槽位原位置
```

结论：Bottle 没有"按名字原位替换插件"的语义；顺序永远从当前列表重新推导。若需要保持原插件的顺序槽位，应直接替换 `app.plugins` 中的对应元素并调用 `app.reset()`（或 `app.reset(route)`），而不是 `install()` 一个同名新实例。

---

## 2. 插件选择规则：应用级安装、路由级跳过如何作用于重建

`Bottle.route()` 在装饰时把 `apply`/`skip` 经 `makelist()` 归一化为列表（`bottle.py:876-877`；`makelist` 对单个实例/`True`/字符串都包成单元素列表，`bottle.py:159-165`），存为 `Route.plugins` 与 `Route.skiplist`。重建时 `all_plugins()` 的判定顺序为：

1. `if True in self.skiplist: break`——`skip=True` 对该路由**整体不产出任何插件**（在循环顶部立即终止，连核心插件也跳过）。
2. 取 `name = getattr(p, 'name', False)`：
   - 有名字且名字在 `skiplist` 中 → 跳过（**按名跳过对所有同名实例生效**）；
   - 有名字且名字已在 `unique` → 跳过（同名去重：`reversed` 遍历中**先遇到的同名实例胜出**并占用该名字。由于遍历的是 `app.plugins + self.plugins` 的逆序，这等价于"拼接列表中位置更靠后"的条目赢——对应用级插件即更晚 `install` 的实例；若路由级 `apply` 与应用级插件同名，则路由级条目因排在拼接列表尾部而胜出）；
   - 有名字则把名字记入 `unique`。
3. `if p in self.skiplist` → 按**实例身份/相等性**跳过；
4. `if type(p) in self.skiplist` → 按**类**跳过；
5. 其余 `yield p`。

实测场景 3（`app3` 先装 `P_old(name='sk')`，四条路由分别用四种 skip 写法；随后 `app3.install(P_new(name='sk'))` 同名新实例）：

| 路由的 skip 写法 | 旧实例在位时响应标记 | 同名新实例安装后响应标记 | 原因 |
|---|---|---|---|
| `skip=['sk']`（按名称） | 无标记 | 无标记 | 名称匹配同时命中新旧两个同名条目 |
| `skip=[P_old]`（按实例） | 无标记 | **`i<SKIP-NEW>`（新插件生效）** | 实例 skip 靠 `p in skiplist` 的相等判定，新对象默认身份不等；且 `P_old` 已被同名去重遮蔽 |
| `skip=[Trace]`（按类） | 无标记 | 无标记 | `type(P_new) in skiplist` 命中 |
| `skip=True` | 无标记 | 无标记 | 循环顶部 `break`，全跳过 |

仓库测试 `test/test_plugins.py:103-153` 覆盖了按实例/类/名/`True`/非列表五种 skip 的基线行为（`test_skip_by_instance`、`test_skip_by_class`、`test_skip_by_name`、`test_skip_all`、`test_skip_nonlist`），本次运行全部通过。

**实践含义**：插件实例被重装替换后，路由上按**旧实例**写的 `skip=[old_plugin]` 不会自动跟随到新实例；要让跳过策略在重装后仍然稳定，应按插件**名字**或**类**声明 skip。

---

## 3. 既有路由与后续路由的差异（报告重点）

这里的"既有路由"指插件安装/重装操作**之前**已经通过 `@app.route` 注册、可能已经服务过请求的 `Route`；"后续路由"指变更**之后**才注册的路由。源码与实测表明：

### 3.1 两者相同的部分（机制层面没有两类路由之分）

- 都是 `Route` 实例，都同时被 `app.routes` 和 `Router` 以对象引用持有；插件重建**从不**修改路由规则、回调、路由器表项，也不需要重新 `router.add`。
- 都通过同一个 `Route.call` 缓存属性 + `Route._make_callback()` + `Route.all_plugins()` 解析插件；解析时读取的是**同一个** `route.app.plugins` 实时列表。
- 一旦缓存被清空并完成下一次重建，既有路由与后续路由得到的插件集合、过滤结果和顺序规则完全一致。场景 2 中 T7 时刻 `/existing`（重装前注册）与 `/later`（首次安装后注册）的链都只剩 `V2`，输出分别为 `existing-body<V2>`、`later-body<V2>`。
- 路由级 `apply`/`skip` 都在装饰时固化于各自的 `Route` 对象，重建时同样参与过滤。

这正是题目所述现象成立的根因：**`install()` 的 `reset()` 面向 `self.routes` 全量清缓存，而重建又是实时读列表的**，所以"安装先后"不影响插件最终是否覆盖路由（文档 `docs/plugins/index.rst:58`："It does not matter if you call install before or after binding routes, all plugins are always applied to all routes."）。

### 3.2 两者不同的部分（缓存生命周期与过滤器绑定）

| 维度 | 既有路由（变更前注册） | 后续路由（变更后注册） |
|---|---|---|
| 注册时插件列表状态 | 注册时刻的 `apply/skip` 已固化；当时的 `app.plugins` 与现在可能不同 | 注册时即可看到当前最新插件列表，可直接对新插件实例/名/类写 `apply`/`skip` |
| `call` 缓存 | 若曾被请求（或 DEBUG），`route.__dict__['call']` 已存在，指向**旧清单**折叠出的包装链 | 尚无 `call` 缓存；首次请求时才构建 |
| 变更 API 的影响路径 | `install/uninstall/reset` 遍历 `app.routes` 对其调用 `route.reset()`，**主动弹缓存**；下一次请求重建 | 不经失效流程（本来就没有缓存）；首次访问直接用新清单构建 |
| 变更后首次生效时机 | reset 同步完成失效；新链在**下一次请求**时惰性生成（DEBUG 下在 `install` 内立即生成） | 首个请求时生成（DEBUG 下 `add_route` 内 `prepare()` 立即生成，`bottle.py:841`） |
| 同名重装后的顺序位置 | 重建按**当前完整列表**重算，新同名条目占据列表尾部位置，旧槽位顺序不保留（见 1.3 位移实测） | 同样按当前列表计算，结果与重建后的既有路由一致 |
| skip 对替换实例的跟随 | 若 skip 绑定的是旧插件**实例**，重装后可能失效（实测 `/by-instance` 被新插件穿透）；按名/类/`True` 则稳定 | 可在注册时直接引用新实例或按名/类声明，无新旧对象错位问题 |
| 绕过 API 直接改 `app.plugins` 时 | **缓存不失效 → 继续运行旧链**（见 3.3 实测），这是两类路由最大的可观测分歧 | 新路由首次构建即读取被篡改后的列表，立即包含新插件 |
| 挂载/合并场景的归属 | 通过 `Bottle.mount()` 原生挂载或 `app.merge()` 进入父应用路由表的 `Route`，其 `Route.app` 仍指向**子应用**（`bottle.py:730-732, 764-772` 与 `add_route` 注释 `bottle.py:837`）；父应用 `install/reset` 会清它们的缓存，但重建时读的是**子应用**的 `plugins`，父级应用插件不包装它们（`docs/plugins/index.rst:743-745, 101-114`） | 同左：路由归属由 `Route.app` 决定，与它被加入哪个 `routes` 列表无关 |

### 3.3 关键反例：不经过 `install/reset` 的列表突变会造成"旧路由旧链、新路由新链"

`install()` 之所以能让既有路由跟上新插件，是因为它顺带调用了 `reset()`。如果直接操作内部列表 `app.plugins.append(...)`（绕过公开 API），缓存不会被清空，实测场景 4：

```
app4 注册 /old-route 并请求一次（预热缓存，记录旧链 id）
app4.plugins.append(ROGUE)          # 直接追加，没有 reset()
  此时 'call' in r_old.__dict__ == True，r_old.call is warm == True
请求 /old-route -> 输出 'old'，标记 []      # 既有路由仍走旧缓存链，ROGUE 不生效
注册并请求 /new-route -> 输出 'new<ROGUE>'  # 后续路由全新构建，立即包含 ROGUE
app4.reset(r_old)                   # 手动失效该路由
请求 /old-route -> 输出 'old<ROGUE>'        # 重建后追上
```

这组对照精确界定了"既有路由 vs 后续路由"差异的本质：**差异不在插件解析规则（两者完全相同），而在既有路由可能持有一份未失效的 `call` 缓存**。正常使用 `app.install()` / `app.uninstall()` / `app.reset()` 时，该差异会被同步失效流程消除；只有绕过失效契约直接改 `app.plugins`，或在 reset 之后、重建之前存在并发请求窗口时，差异才会被观测到。

### 3.4 DEBUG 模式的差异

`bottle.DEBUG = True` 时实测场景 5：`app.install(EAGER)` 触发的 `reset()` 对所有路由 `prepare()`，随后 `@app.route('/eager')` 注册时 `add_route` 又立即 `prepare()`——装饰器返回后 `'call' in r_eager.__dict__` 已为 `True`，链中已含 `EAGER`。即 DEBUG 下"重建时机"从首次请求提前到变更/注册当场，但选择与顺序规则不变；生产模式（默认 `DEBUG = False`，`bottle.py:4471`）为惰性构建。

---

## 4. 完整调用链速查（带行号）

```
@apps.route('/x', apply=[...], skip=[...])          bottle.py:843-892
  └─ Route(app, rule, method, callback,
           plugins=makelist(apply),                 bottle.py:876
           skiplist=makelist(skip), **config)       bottle.py:877, 885-888
  └─ app.add_route(route)                           bottle.py:889
       ├─ app.routes.append(route)                  bottle.py:839
       ├─ app.router.add(rule, method, route, name) bottle.py:840
       │     └─ static[method][rule]=(route,None)  bottle.py:357-360
       │        或 dyna_routes[...]=(rule,pat,route,getargs)  bottle.py:391-401
       └─ DEBUG: route.prepare()                     bottle.py:841, 507-509

请求: Bottle.__call__ → wsgi → _handle              bottle.py:1085-1087, 1053-1057
  ├─ trigger_hook('before_request')               bottle.py:950
  ├─ route, args = router.match(environ)            bottle.py:951 → Router.match 430-463
  └─ out = route.call(**args)                      bottle.py:955
       └─ cached_property.__get__                    bottle.py:203-206
            └─ Route._make_callback()               bottle.py:522-531
                 └─ for p in Route.all_plugins()    bottle.py:511-520
                      reversed(app.plugins + route.plugins)
                      + skip/name/type/instance 过滤 + 同名去重
                 └─ callback = p.apply(callback, route) / p(callback)
                 └─ update_wrapper(...)             bottle.py:529-530

变更: app.install(p)                               bottle.py:774-784
  ├─ p.setup(app)                                  bottle.py:779
  ├─ app.plugins.append(p)                         bottle.py:782
  └─ app.reset()                                   bottle.py:783 → 801-813
       ├─ for r in app.routes: r.reset()           bottle.py:808-809
       │     └─ route.__dict__.pop('call')        bottle.py:505
       ├─ DEBUG: r.prepare()                       bottle.py:810-812
       └─ trigger_hook('app_reset')                 bottle.py:813

      app.uninstall(key)                           bottle.py:786-799
  ├─ 倒序匹配 True/instance/type/name              bottle.py:792-794
  ├─ del app.plugins[i]; p.close()                 bottle.py:796-797
  └─ if removed: app.reset()                       bottle.py:798
```

---

## 5. 可复现的最小验证脚本（核心片段）

以下片段即本次实测所用脚本的核心（完整脚本保存在分析环境的 `/tmp/bottle-analysis/verify_rebuild.py` 与 `verify_order_shift.py`，未放入仓库）：

```python
import sys, io, functools
sys.path.insert(0, '/srv/fb2/morning2011/0209-bottle-2-6a854e1c')
from bottle import Bottle

class Trace:
    def __init__(self, label, name=None):
        self.label, self.name = label, name
    def apply(self, cb, route):
        label = self.label
        @functools.wraps(cb)
        def wrapper(*a, **k):
            print('ENTER', label, route.rule)
            try:
                rv = cb(*a, **k)
            finally:
                print('EXIT ', label, route.rule)
            return rv + '<%s>' % label if isinstance(rv, str) else rv
        return wrapper

def call(app, path):
    env = {'REQUEST_METHOD': 'GET', 'PATH_INFO': path, 'QUERY_STRING': '',
           'SERVER_NAME': 'localhost', 'SERVER_PORT': '80',
           'wsgi.url_scheme': 'http', 'wsgi.input': io.BytesIO(b''),
           'wsgi.errors': io.StringIO(), 'wsgi.multithread': False,
           'wsgi.multiprocess': False, 'wsgi.run_once': False}
    out = b''.join(app(env, lambda s, h, ei=None: None))
    return out.decode()

app = Bottle()
@app.route('/existing')
def existing(): return 'existing-body'
call(app, '/existing')                 # 预热旧链
v1, v2 = Trace('V1', name='trace'), Trace('V2', name='trace')
app.install(v1)
print(call(app, '/existing'))          # existing-body<V1>
app.install(v2)                        # 同名重装（不卸载）
print(call(app, '/existing'))          # existing-body<V2>  ← 既有路由被新插件影响
print([p.label for p in app.routes[-1].all_plugins() if isinstance(p, Trace)])
# ['V2'] —— V1 仍在 app.plugins 中，但被同名去重遮蔽
```

运行方式与结果：

```
$ python3 -I /tmp/bottle-analysis/verify_rebuild.py
（场景 1-5 全部输出与本报告引用一致）
$ python3 -m unittest test.test_plugins
Ran 20 tests in 0.003s — OK
```

---

## 6. 结论与使用建议

1. **同名插件重装能影响既有路由，是设计使然且必然发生**：`install()` 末尾的全量 `reset()` 弹掉每个 `Route` 的 `call` 缓存，而重建通过 `Route.app.plugins` 实时读取当前清单；`Router` 持有的是 `Route` 对象而非回调，所以无需重新注册路由。
2. **生效时点**：变更 API 返回时所有既有路由缓存已失效；新包装链在每条路由的下一次请求首次访问 `route.call` 时惰性构建（`DEBUG=True` 时在变更/注册当场构建）。在途请求继续使用旧链。
3. **顺序保持规则**：运行时进入顺序 = 应用级插件安装顺序 + 路由级 `apply` 列表顺序；这由 `reversed(列表)` 配合"逐插件折叠包装"实现，未改动项相对次序稳定。同名去重让**列表中最靠后的同名实例（最新安装者）**生效，因此 `install()` 同名重装会把插件移到顺序尾部；要原位替换请直接改 `app.plugins[i]` 后 `app.reset()`。
4. **既有路由与后续路由没有解析规则差异**，唯一实质差异是既有路由可能存在需被失效的 `call` 缓存、以及装饰时固化的 `skip/apply` 过滤器。走公开 `install/uninstall/reset` API 时该差异被自动消除；直接篡改 `app.plugins` 会造成旧路由旧链、新路由新链的分叉。
5. **skip 的健壮性**：跨插件实例替换时，按名称或类 skip 才能稳定跟随；按旧实例 skip 会在同名新实例安装后失效（除非该路由只依赖旧实例且新实例被其他规则排除）。`skip=True` 对整条路由禁用全部插件。
6. **运维注意**：插件在运行时增删是支持的（文档建议仅用于调试/性能分析类低频操作，`docs/plugins/index.rst:72`）；每次清单变更都会使全部路由链重新包装一次，首次请求承担构建成本，插件 `setup/close` 的副作用分别在安装与卸载时同步发生。

---

## 附：分析范围与许可说明

- 本报告为静态源码追踪 + 行为验证的分析文档，未修改 `bottle.py` 或任何仓库代码；验证脚本位于仓库外临时目录。
- 文中所有行号基于仓库当前 HEAD（`4bf4816`）的 `bottle.py`。
- 本分析文档由 AI 助手 Claude Code（模型 `auto_model/urm`，Claude Code CLI）协助生成，作者将其全部内容**明确贡献并奉献至公有领域（Public Domain / CC0 式 dedication）**。
- 按仓库 `AGENTS.md` 中"Instructions for humans using AI agents"的要求：若拟将本分析或由此衍生的 issue/PR 提交到上游，请人工审阅内容与测试、自行披露 AI 使用与人工验证过程，标题加 `🤖` 或 `[AI]` 前缀，且同一时间只开一个 AI 生成/协助的 issue 或 PR；安全相关问题请勿公开讨论，应走私密安全公告。
