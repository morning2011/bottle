# Bottle 响应头合并机制分析：单值读取与多值传输的分流

> 分析对象：本仓库 `bottle.py`（版本 `0.14-dev`，HEAD `4bf4816`）
> 验证环境：Python 3.12.3（Linux），`python3 -m pytest test/ -q` → **381 passed**
> 验证方式：通读实现 + 对 `HeaderDict`/`BaseResponse` 做容器级探针 + 用原始 WSGI `start_response` 捕获（不做逗号合并）跑通端到端场景。本文所有"实测"结果均来自上述探针，未修改任何框架代码。

## 0. 一句话结论

Bottle 的响应头在内存中只有**一种存储形态**：

```
self._headers : { 规范头名(str) -> [值1, 值2, ...] }
```

"单值读取"和"多值传输"不是两套数据，而是对同一个值列表的**两个投影**：

- 所有字典式/属性式读取（`response['X']`、`get_header`、`response.headers['X']`、`content_type` 等）统一取列表的**最后一个元素** `[-1]`；
- 发送阶段的 `BaseResponse.headerlist` 把列表**逐值展开**成多个 WSGI `(name, value)` 元组，同名头在传输线上保留为多个字段。

因此，只要写入路径是"追加"，调用方读到的单值就是线上多值中的**最后一个**，二者天然一致；产生差异的全部来源只有五类：**单值写回会把列表替换成单元素列表（折叠）**、**对象替换（`HTTPResponse.apply`）换掉整个存储**、**发送期过滤/默认值注入**、**编码投影**、**时序与下游合并**。下文逐段拆解。

---

## 1. 整体数据流

```
 handler / 钩子 / 错误处理 / 挂载的子应用
        │
        │  写入（三种语义不同的入口）
        ├─ response['X']=v  / set_header / headers['X']=v / replace
        │        → _headers[hkey('X')] = [hval(v)]      【替换：桶被折叠为 1 个值】
        ├─ add_header / headers.append
        │        → _headers.setdefault(hkey('X'), []).append(hval(v))  【追加：列表累积】
        ├─ Response(headers=[(n,v), ...]) 构造器
        │        → 每一对都走 add_header                【成对重复也保留】
        └─ set_cookie(...)
                 → self._cookies (SimpleCookie 罐)       【独立通道，发送时才展开】
        │
        ▼
 _headers = { 'X-Multi': ['one','two','three'], ... }   ← 唯一事实源
        │
        ├─ 读取投影（调用方可见）
        │    response['X-Multi'] / get_header / headers['X-Multi'] / .get
        │        → list[-1] = 'three'                    （单值）
        │    headers.getall('X-Multi') / allitems()
        │        → ['one','two','three'] / 全部二元组     （多值）
        │    headers.items() / keys() / iter()
        │        → 每规范名只出现一次，值取最后
        │
        ▼
 发送投影 BaseResponse.headerlist (bottle.py:1731)
        for name, values in _headers.items():
            状态码黑名单过滤整个桶 (204/304)
            for value in values:
                out.append((name, encode_wsgi(value)))    ← 每个值一个元组，同名重复
        缺失 Content-Type 时补默认值
        追加 cookie 罐中的每个 Set-Cookie
        │
        ▼
 Bottle.wsgi → start_response(status_line, response.headerlist, exc_info)
        (bottle.py:1066)  —— headerlist 此刻物化为普通 list，之后再改 _headers 也无效
        │
        ▼
 WSGI 服务器 / 客户端：每个元组一个头字段（重复字段 = 多个同名头行）
 部分下游（如本仓 test/tools.py 的 urlopen）会把同名值用 ', ' 合并成一个字符串
```

关键代码位置索引见文末 [附录 A](#附录-a代码位置索引)。

---

## 2. 名称归一化：大小写与下划线在哪里被"分流到同一个桶"

### 2.1 规范函数 `_hkey`

所有响应头名称在进入存储前都经过 `_hkey`（`bottle.py:1557-1562`）：

```python
@functools.lru_cache(1024)
def _hkey(key):
    key = touni(key)
    if '\n' in key or '\r' in key or '\0' in key:
        raise ValueError("Header names must not contain control characters: %r" % key)
    return key.strip().title().replace('_', '-')
```

规则按执行顺序是：`转 Unicode → 拒绝 CR/LF/NUL → strip 空白 → title() 首字母大写化 → 下划线替换为连字符`。

实测归一化结果（Python 3.12）：

| 调用方拼写 | `_hkey` 规范键 | 说明 |
|---|---|---|
| `'X-Foo'` | `'X-Foo'` | 已是规范形 |
| `'x-foo'` | `'X-Foo'` | 纯大小写差异被抹平 |
| `'X_FOO'` | `'X-Foo'` | 下划线 + 大写，先 title 再换 `-` |
| `'x_foo'` | `'X-Foo'` | 下划线拼写与连字符拼写同桶 |
| `'X-FOO_Bar'` | `'X-Foo-Bar'` | 混合分隔符同样收敛 |
| `'  x-foo  '` | `'X-Foo'` | 首尾空白被 strip |
| `'content_type'` | `'Content-Type'` | 关键字参数常用的下划线形 |
| `'Content-Type'` | `'Content-Type'` | 与黑名单集合中的常量形一致 |
| `'X--D'` | `'X--D'` | **连续连字符保留，不折叠** |
| `'x__y'` | `'X--Y'` | 双下划线 → 双连字符（分隔符数量保留） |

由此得到第一条核心分流结论：

> **大小写差异和 `_`/`-` 拼写差异在"写入桶键"和"发送线上名称"两个阶段都被归一化为同一个 Title-Case + 连字符规范名。** 调用方用任意一种拼写读，命中的都是同一个列表；线上发出的名称也一律是规范形（例如写入 `x_custom`，线上收到的是 `X-Custom`）。HTTP 头名称按 RFC 9110 本就大小写不敏感，因此这是语义安全的规范化，但对原始套接字抓包或对拼写敏感的严格断言可见。

归一化还带来两个安全/性能细节：

- `_hkey`/`_hval`（`bottle.py:1565-1569`）在**写入时**拒绝名称和值中的 `\n`、`\r`、`\0`，从源头阻断响应头注入（实测 6 种含控制字符的名称/值全部抛 `ValueError`）。
- `_hkey` 带 `lru_cache(1024)`，热路径上重复拼写不重复计算。

### 2.2 与 WSGI/CGI 侧下划线约定的对称

请求侧的 `WSGIHeaderDict._ekey`（`bottle.py:2207-2212`）做的是反向映射：

```python
key = key.replace('-', '_').upper()          # 'X-Foo' -> 'X_FOO'
if key in self.cgikeys: return key           # Content-Type / Content-Length
return 'HTTP_' + key                          # -> 'HTTP_X_FOO'
```

即 WSGI environ 用 `HTTP_X_FOO` 表示 `X-Foo`，而用 `request.headers['X_Foo']` 或 `request.get_header('X-Foo')` 都能取到。请求入站的 `_wsgi_recode`（`bottle.py:106-110`）负责把 PEP-3333 的 latin-1 字符串还原为 Unicode（UTF-8 优先、`surrogateescape` 兜底），最近的安全提交 `4bf4816` 所在快照即包含这套"严格限定编码转换"的处理。响应侧 `headerlist` 的编码（见 5.3）与之对称。

### 2.3 一个容易误判的构造器差异

`HeaderDict` 自身的构造/更新走 `MutableMapping.update`，最终调用被覆盖的 `HeaderDict.__setitem__`（替换语义）。因此：

```python
HeaderDict([('X-Dup', '1'), ('X-Dup', '2')]).getall('x_dup')  # -> ['2']
HeaderDict().update([('X-Upd', 'a'), ('X-Upd', 'b')])         # -> ['b']
```

而 `BaseResponse.__init__` 对 `headers=[...]` 中的每一对**显式调用 `add_header`**（`bottle.py:1627-1631`），所以：

```python
Response(headers=[('X-Dup', 'a'), ('x_dup', 'b')]).headerlist
# -> [('X-Dup', 'a'), ('X-Dup', 'b'), ('Content-Type', '...')]
```

同样是"重复键 + 不同拼写"，`Response(headers=...)` 保留多值，`HeaderDict(pairs)` 折叠为最后一个——这是两条入口语义不同的实证，使用时需要区分。

---

## 3. 写入阶段的分流：重复设置（替换）与显式追加（累积）

### 3.1 所有"单值写"入口都是**整桶替换**

下列入口最终都执行 `self._headers[_hkey(name)] = [_hval(value)]`（或等价的 `HeaderDict.__setitem__`）：

| 入口 | 代码位置 | 底层动作 | 对已有多值桶的影响 |
|---|---|---|---|
| `response['X'] = v` | `BaseResponse.__setitem__` `bottle.py:1706-1707` | `_headers[hkey] = [hval(v)]` | **整个列表被换成 `[v]`，旧值全部丢失** |
| `response.set_header('X', v)` | `bottle.py:1714-1717` | 同上 | 同上（文档明言 "replacing any previously defined headers with the same name"） |
| `response.headers['X'] = v` | `HeaderDict.__setitem__` `bottle.py:2176-2177` | `self.dict[hkey] = [hval(v)]` | 同上 |
| `response.headers.replace('X', v)` | `HeaderDict.replace` `bottle.py:2182-2183` | 同上 | 同上 |
| `HeaderDict` 构造 / `update` / `setdefault`（命中缺失键时） | `bottle.py:2163-2165` + MutableMapping | 经 `__setitem__` | 逐键替换；重复 pair 只留最后 |
| `HeaderProperty.__set__`（如 `response.content_type = ...`） | `bottle.py:1583-1584` | 转调 `obj[name] = value` | 同上 |

注意基类 `MultiDict.__setitem__`（`bottle.py:2075-2076`）本来是**追加**（`self.append(key, value)`，这是 `MultiDict` "行为像普通 dict 但可存多值"的约定，见 `test/test_mdict.py:24-30`）；`HeaderDict` 特意覆盖为替换，其类文档（`bottle.py:2160-2161`）明确写道：

> A case-insensitive version of `MultiDict` that defaults to **replace the old value instead of appending it**.

仓库测试 `test/test_mdict.py:32-39` 把这一契约固化了：

```python
m = HeaderDict(abc_def=5)
m['abc_def'] = 6
self.assertEqual(['6'], m.getall('abc_def'))   # 重复设置 => 桶里只剩 ['6']
m.append('abc_def', 7)
self.assertEqual(['6', '7'], m.getall('abc_def'))  # 显式 append => 累积
```

**实测三连替换**（三种 API 混用、三种拼写）：

```python
r = Response()
r['X-R'] = 'set1'
r.set_header('x_r', 'set2')
r.headers['X_R'] = 'view-set3'
r._headers   # -> {'X-R': ['view-set3']}
r['x-r']     # -> 'view-set3'
```

### 3.2 显式追加入口是**列表累积**

| 入口 | 代码位置 | 底层动作 |
|---|---|---|
| `response.add_header('X', v)` | `bottle.py:1722-1724` | `_headers.setdefault(hkey(name), []).append(hval(value))` |
| `response.headers.append('X', v)` | `HeaderDict.append` `bottle.py:2179-2180` | 同上（作用于同一个 `_headers` dict） |

`response.headers` 属性（`bottle.py:1689-1695`）每次访问都新建一个 `HeaderDict`，但把它的 `.dict` 直接别名到 `response._headers`：

```python
hdict = HeaderDict()
hdict.dict = self._headers
return hdict
```

实测 `response.headers.dict is response._headers` 为 `True`。因此通过 `response.headers` 的任何写操作都直接落在 Response 的事实存储上，不存在"两个头表不同步"的问题。

**实测追加序列**（`set` 一次 + 两种拼写 `add`/`append`）：

```python
r.set_header('X-Multi', 'one')
r.add_header('x_multi', 'two')
r.headers.append('X_MULTI', 'three')
r.headers.getall('X-multi')   # -> ['one', 'two', 'three']
r['X-Multi']                  # -> 'three'   ← 单值视图永远是最后一个
r.headerlist                  # -> 三个同名元组（见第 5 节）
```

### 3.3 插入顺序与规范键的位置

Python dict 保留首次插入顺序；对**已存在**的规范键做 `_headers[key] = [...]` 只替换值、不移动键位置。实测：

```python
r2.add_header('X-A', '1')      # 插入顺序：X-A
r2.set_header('X-B', '2')      # 插入顺序：X-A, X-B
r2['x-a'] = '3'                # 替换既有 X-A 的列表，键位置不变
r2.headerlist
# -> [('X-A', '3'), ('X-B', '2'), ('Content-Type', 'text/html; charset=UTF-8')]
```

所以线上同名头的**组内顺序**等于该值在列表中的追加顺序；不同头名之间的顺序等于它们规范键首次进入 `_headers` 的顺序（cookie 与默认 CT 例外，见 5.4/5.5）。

### 3.4 Cookie 是独立的第二通道

`response.set_cookie(...)` 不写 `_headers`，而是写入 `self._cookies`（`SimpleCookie`，`bottle.py:1801-1825`）。发送时 `headerlist` 末尾为每个 cookie 追加一个 `('Set-Cookie', c.OutputString())`（`bottle.py:1742-1744`）。

这造成两个值得注意的分流：

1. **Cookie 罐里的 `Set-Cookie` 与手工 `add_header('Set-Cookie', ...)` 分属两个存储**。手工项在 `_headers` 循环中按插入顺序展开；罐 cookie 在最后统一追加。实测 `/cookies` 路由（先 `set_cookie('c1')`、`set_cookie('c2', path='/x')`，再 `add_header('Set-Cookie','manual=m')`）的原始线上顺序为：

   ```
   ('Set-Cookie', 'manual=m')          # 来自 _headers（handler 中后写入，但键插入更早？）
   ('Content-Length', '2')             # _cast 阶段补入
   ('Content-Type', 'text/html; ...')  # 发送期默认注入
   ('Set-Cookie', 'c1=v1')             # cookie 罐
   ('Set-Cookie', 'c2=v2; Path=/x')    # cookie 罐
   ```

   （手工 `Set-Cookie` 键在 handler 中首次插入 `_headers`，早于 `_cast` 补的 `Content-Length`；而罐 cookie 永远在 `headerlist` 末尾追加。）

2. `Set-Cookie` 是**不能按逗号合并**的头（一个字段内含 `Expires=Wed, ...` 等逗号属性），所以多 cookie 必须以多个独立元组传输——Bottle 的双通道设计恰好保证了这一点。仓内测试 `test/test_wsgi.py:158-171` 也专门验证两个 cookie 各自出现；`test/tools.py:166-169` 之所以用 `try: ...['header'].get_all('Set-Cookie')` 再回退到 `split(',')`，正是因为测试桩的 `result['header']` 是个把重复头逗号拼接的普通 dict。

### 3.5 跨对象与跨边界的合并路径

| 场景 | 机制 | 多值是否保留 | 实测 |
|---|---|---|---|
| `redirect(url)` | `res = response.copy(cls=HTTPResponse)`（`bottle.py:2707`）；`copy()` 对 `_headers` 做 `dict((k, v[:]) ...)` 浅拷贝列表（`bottle.py:1642`），再在副本上 `set_header('Location', ...)` 并抛出 | **保留**：全局 response 上已追加的多值被复制进异常响应，`_handle` 的 finally 再 `out.apply(response)`（`bottle.py:959-960`）写回 | `/redirect` 原始捕获含 `('X-Redirect','r1'), ('X-Redirect','r2')` 与 `Location` |
| handler `return HTTPResponse(...)` | 路由返回值在 `_handle` finally 中 `out.apply(response)`；`HTTPResponse.apply`（`bottle.py:1912-1917`）直接 `other._headers = self._headers`——**替换引用而非合并** | **不保留全局 response 上的头**：旧 `_headers` dict 被孤儿化 | `/return-fresh`：先 `add_header('X-Lost','a'/'b')` 再 `return HTTPResponse('fresh', headers=[('X-Fresh','f1'),('x_fresh','f2')])`，线上只有两个 `X-Fresh`（构造器 pairs 经 add_header 保留多值），`X-Lost` 完全消失 |
| 未捕获异常 → `HTTPError` | `Bottle._handle` 中 `HTTPError(500,...)` 后 `out.apply(response)`（`bottle.py:975-976`）；`_cast` 的 HTTPError 分支再次 apply 并调用错误处理器（`bottle.py:1003-1007`） | 异常对象自带的头（`abort(code, text)` 不带头）覆盖全局存储；自定义错误处理器仍可再操作全局 `response`（如 `test/test_wsgi.py:122-126` 改状态码） | 代码路径确认 |
| 挂载普通 WSGI 应用 | `_mount_wsgi` 的 `start_response` 对**每个**传入元组执行 `rs.add_header(name, value)`（`bottle.py:686-694`），子应用的重复头被逐个追加进挂载响应；随后 `rs` 作为路由返回值经 `apply` 成为父应用 response | **保留**：元组级遍历 + add_header 正是多值合并 | `/sub/foo` 原始捕获：`('X-Mounted','a'), ('X-Mounted','b'), ('X-Other','z')` |
| 挂载 Bottle 子应用 | 子应用走完整 `Bottle.wsgi`，其 `headerlist` 同样逐值展开，再经上述 WSGI 挂载包装收回 | **保留**，且非 ASCII 值经 `_wsgi_recode` 还原后在父端重新编码，往返正确 | 子应用 `/child/h` 实测：`X-Multi` 2 个元组、两个手工 `Set-Cookie` 各 1 个、`X-Uni='öäü'` 经 latin1→utf8 还原为 `öäü` |
| `Response.copy()` | 列表 `v[:]` 复制（字符串不可变，等价深拷贝值） | 副本与原件此后互不影响 | 实测原件 `['a','b']`，副本追加 `'c'` 后为 `['a','b','c']`，原件不变 |

> 注意 `HTTPResponse.apply` 是**引用赋值**：apply 之后 `response._headers` 与该 HTTPResponse 的 `_headers` 是同一个 dict。好在后续所有修改都经过同一个规范键接口，不会出现两份状态；但如果在 apply 之后同时持有并修改两个对象，看到的是同一份存储。

---

## 4. 读取阶段的分流：谁看到"最后一个"，谁看到"全部"

### 4.1 读取 API 投影对照表

| 调用方式 | 代码位置 | 返回投影 | 缺失时 |
|---|---|---|---|
| `response['X']` | `BaseResponse.__getitem__` `bottle.py:1703-1704` | `_headers[hkey(X)][-1]`（**最后值**） | `KeyError` |
| `response.get_header('X', default)` | `bottle.py:1709-1712` | `dict.get(hkey(X), [default])[-1]`（**最后值**） | 返回 `default`（默认 `None`） |
| `response.content_type` 等 `HeaderProperty` | `bottle.py:1572-1587, 1747-1752` | 内部调 `get_header(name, default)`，再经 reader（如 `content_length=int`、`expires` 转 datetime） | `content_type` 默认 `''`；`content_length` 默认 `-1` |
| `response.headers['X']` | `HeaderDict.__getitem__` `bottle.py:2173-2174` | `dict[hkey(X)][-1]`（最后值） | `KeyError` |
| `response.headers.get('X', default, index=-1)` | `HeaderDict.get` → `MultiDict.get` `bottle.py:2188-2189, 2095-2110` | 按 `index` 取列表元素，默认 `-1`（最后）；支持 `type` 转换且吞异常 | `default` |
| `response.headers.getall('X')` | `HeaderDict.getall` `bottle.py:2185-2186` | **完整值列表（活引用）** | `[]` |
| `response.headers.allitems()` | `MultiDict.allitems` `bottle.py:2087-2088` | `(规范名, 每个值)` 的全部二元组，含重复名 | — |
| `response.headers.items()` | `MultiDict.items` `bottle.py:2084-2085` | `(规范名, 最后值)`，每个规范名一条 | — |
| `response.headers.keys()` / `iter()` | `bottle.py:2078-2079, 2063-2064` | 规范键视图，**每个合并后的名只出现一次** | — |
| `'X' in response` / `'X' in response.headers` | `bottle.py:1697-1698 / 2167-2168` | 规范键成员判断（与拼写无关） | — |
| `del response['X']` / `del response.headers['X']` | `bottle.py:1700-1701 / 2170-2171` | **删除整个规范桶的全部值** | 键不存在时 `KeyError` |
| `response.headers.filter(names)` | `bottle.py:2191-2194` | 按规范名批量删整桶 | — |

### 4.2 实测：同一个多值桶在不同读取口中的形状

对 `{'X-Merge': ['b', 'c']}`（一次替换 + 一次追加形成）：

```text
response 级 / HeaderDict 级单值读取 : 'c'
getall('x_merge')                    : ['b', 'c']
list(headers.keys())                 : ['X-Merge']            # 名字不重复
list(headers.items())                : [('X-Merge', 'c')]     # 值折叠为最后
list(headers.allitems())             : [('X-Merge', 'b'), ('X-Merge', 'c')]
dict(headers)                        : {'X-Merge': 'c'}       # 普通 dict 复制 => 丢 'b'
HeaderDict(headers.items())          : getall('X-Merge') == ['c']  # 经 items 重建 => 折叠
```

两个容易被忽视的细节：

- **`getall()` 返回的是内部活列表本身**（`self.dict.get(key) or []`，不是副本）。对返回列表 `append`/`sort` 会直接改动存储——实测 `d.getall('X-Merge').append('live-append')` 后 `getall` 变为 `['b','c','live-append']`。这既是便利（可直接原地维护多值），也是别名陷阱。
- **`HeaderDict.get` 的大小写不敏感有专门回归测试**（`test/test_mdict.py:41-47`）：先写 `d['UPPER']='UPPER'` 再写 `d['lower']='lower'`（两个不同规范桶 `'Upper'`、`'Lower'`），`d.get('upper')` 命中 `'UPPER'`、`d.get('LOWER')` 命中 `'lower'`。注意这里两个键规范后不同，所以是两个桶；若写的是 `'UPPER'` 与 `'upper'`，第二次替换会把第一个桶折叠。

### 4.3 调用方（handler/钩子/插件）在请求内看到的快照

端到端探针在 handler 内记录的调用方视图与随后 `start_response` 捕获的原始线上元组对照：

| 路由 | handler 内操作 | 调用方单值视图 | `getall` 视图 | 线上原始元组 |
|---|---|---|---|---|
| `/replace` | 三种拼写各做一次**替换式**写 | `item='third'` | `['third']` | `('X-Merge','third')` ×1 |
| `/append` | `set` + 两种拼写 `add/append` | `item='three'` | `['one','two','three']` | `('X-Multi','one'),('X-Multi','two'),('X-Multi','three')` |
| `/collapse` | 两次 `add_header` 后，`after_request` 钩子里执行 `response['X-Collapse'] = response['X-Collapse']` | 钩子读到 `'v2'`，回写后桶=`['v2']` | — | `('X-Collapse','v2')` ×1（**`v1` 被读-改-写折叠**） |
| `/cookies` | 2 cookie + 1 手工 Set-Cookie | — | — | 5 个 Set-Cookie 元组（见 3.4 顺序） |

`/collapse` 是最典型的"调用方看到的单值反过来破坏多值传输"的真实路径：`after_request` 钩子（或插件、审计/日志中间件）若用单值 API 读取后再用单值 API 回写，即使意图只是"原样透传"，也会把列表压缩成最后一个值。探针中该钩子是注册在应用上的 `@app.hook('after_request')`，与生产中常见的响应改写钩子形态一致。

---

## 5. 最终发送阶段：`headerlist` 如何把存储分流到 WSGI

### 5.1 展开规则：逐值、同名、保序

`BaseResponse.headerlist` 是一个 property（`bottle.py:1731-1745`），每次访问都**新建**一个 list：

```python
headers, out = self._headers, []
remove = self.bad_headers.get(self._status[0]) or ()
for name, values in headers.items():          # 规范键（首次插入序）
    if name in remove: continue              # 状态码黑名单：整桶跳过
    for value in values:                     # 列表顺序 = 写入顺序
        out.append((name, value if value.isascii()
                    else value.encode('utf8', 'surrogateescape').decode('latin1')))
if 'Content-Type' not in headers and 'Content-Type' not in remove:
    out.append(('Content-Type', self.default_content_type))
if self._cookies:
    for c in self._cookies.values():
        out.append(('Set-Cookie', c.OutputString()))
return out
```

要点：

1. **每个列表元素产生一个独立元组，名称复用规范键**——这就是"保留多值传输语义"的落点。WSGI（PEP 3333）允许 `headerlist` 中出现同名元组，WSGI 服务器（wsgiref/gunicorn/uwsgi 等）会把每个元组写成独立的响应头行。
2. 单值桶（长度 1）与多值桶（长度 N）走同一循环，没有任何"合并成逗号串"的步骤——**Bottle 自身在发送层不做逗号合并**。
3. `iter_headers()`（`bottle.py:1726-1729`）只是返回 `self.headerlist` 的别名；`BaseResponse.__repr__`（`bottle.py:1849-1853`）也基于它打印，所以 `repr(response)` 看到的是"线上形态"而非单值视图。

### 5.2 状态码黑名单：读得到、发不出

`bad_headers`（`bottle.py:1601-1608`）按状态码整桶过滤：

- **204 No Content**：`Content-Type`、`Content-Length`；
- **304 Not Modified**：`Allow`、`Content-Encoding`、`Content-Language`、`Content-Length`、`Content-Range`、`Content-Type`、`Content-Md5`、`Last-Modified`。

实测：

```text
204：set_header('Content-Length','10') + add X-Custom×2
     读取阶段：response.get_header('Content-Length') == '10'
              response.headers.getall('X-Custom') == ['keep1','keep2']
     发送阶段 headerlist == [('X-Custom','keep1'), ('X-Custom','keep2')]
     （Content-Length 被过滤；Content-Type 既不在存储中、又在 remove 集合，故默认值也不注入）

304：set Content-Type: text/plain + add X-Keep: yes
     headerlist == [('X-Keep','yes')]
```

仓内回归测试在 `test/test_wsgi.py:52-70`（`get204`/`get304`，注意这两个方法名未以 `test_` 开头、由测试机制按名调用的既有写法）遍历 `headerlist` 断言黑名单头不出现。此外 `Bottle.wsgi`（`bottle.py:1059-1062`）对 100/101/204/304 与 `HEAD` 请求把响应体清空，但**头列表仍照常传入 `start_response`**（过滤已在 property 内完成）。

这是一类"读取视图与线上视图刻意不一致"：存储与单值读取完整保留黑名单头，发送投影按 RFC 语义删除。

### 5.3 值编码：Unicode 存储与 PEP-3333 latin-1 线表示

WSGI 要求头值是 latin-1 可编码的 `str`。Bottle 的策略（`bottle.py:1739`）：

- ASCII 值原样；
- 非 ASCII 的 Unicode 值先 `encode('utf8', 'surrogateescape')` 得到 UTF-8 字节，再 `decode('latin1')` 变成"每个字节一个码点"的字符串交给 WSGI 服务器；服务器按 latin-1 编码上线后，线上字节就是原始 UTF-8。

实测往返：

```text
存储/调用方读到：'öäü'
headerlist 元组值：'Ã¶Ã¤Ã¼'（即 'öäü'.encode('utf8').decode('latin1')）
对元组值执行 .encode('latin1').decode('utf8') -> 'öäü'  ✓
```

这与请求侧 `_wsgi_recode`（`bottle.py:106-110`，latin1→字节→UTF-8 还原，非法字节用 surrogateescape 保留）互为逆操作；挂载边界上的 `_wsgi_recode(v)`（`bottle.py:690`）让跨应用传递的非 ASCII 头也能正确往返。因此**调用方看到的 Unicode 与客户端收到的 UTF-8 字节在语义上一致**，只是 WSGI 层的中间字符串形状不同。

### 5.4 默认 `Content-Type` 只在发送投影中存在

`_cast` 会为空体/字节体补 `Content-Length`（`bottle.py:988-999`，用 `_setdefault_header`，不覆盖已有值）；而默认 `Content-Type: text/html; charset=UTF-8`（`default_content_type`，`bottle.py:1599`）**只在 `headerlist` 构造时追加**（`bottle.py:1740-1741`），不写回 `_headers`。实测：

```python
r = Response()
r['Content-Type']            # KeyError: 'Content-Type'
r.content_type               # ''（HeaderProperty 的 default=''，bottle.py:1747）
r.charset                    # 'UTF-8'（解析不到 charset= 时的默认，bottle.py:1754-1759）
r.headerlist 中含            # ('Content-Type', 'text/html; charset=UTF-8')
```

含义：在 handler/钩子阶段读取 `response.content_type` 可能得到空串（若没人显式设置），但客户端一定收到默认 HTML 类型；`_cast` 对 `str` 响应体编码时用的是 `response.charset`（默认 UTF-8，`bottle.py:1043`），与默认 CT 中的 charset 保持一致。

### 5.5 调用点与时序边界

最终调用在 `Bottle.wsgi`（`bottle.py:1066`）：

```python
start_response(response.status_line, response.headerlist, exc_info)
```

`response` 是模块级 `LocalResponse()` 单例（`bottle.py:4531`；`LocalResponse` 用 `_local_property()` 为 `_status/_cookies/_headers/body` 提供线程本地存储，`bottle.py:1884-1894`），每个请求在 `Bottle._handle` 开头 `response.bind()`（即 `BaseResponse.__init__`）重置存储（`bottle.py:945`）。

两个时序事实直接影响"读取 vs 发送"：

1. **`response.headerlist` 在调用 `start_response` 时求值一次**，传入的是具体 list；此后对 `_headers` 的修改不会再影响本次响应。
2. Bottle 对生成器响应会在 `_cast` 中**预取第一个非空 chunk**（`bottle.py:1019-1048`），所以"第一个 `yield` 之前"（以及跳过空 yield 期间）执行的头设置来得及进入 `headerlist`；但**第一个 yield 之后、服务器迭代 body 期间**才执行的头设置发生在 `start_response` 之后，永远不会上线。实测 `/late`：

   ```python
   def gen():
       yield 'first'
       response.add_header('X-Late', 'late')   # 消费到第二个 chunk 时才执行
       yield 'second'
   ```

   原始捕获只有默认 `Content-Type`（生成器分支不补 Content-Length）；`b''.join(app(...))` 迭代完后，handler 侧 `bottle.response.get_header('X-Late') == 'late'`——**调用方状态里有，客户端线上没有**。

---

## 6. 端到端实测总表（原始 WSGI 捕获）

下表全部来自同一探针：自建 `Bottle()` 应用，用 `wsgiref.util.setup_testing_defaults` 构造环境，自定义 `start_response` 原样保存 `headerlist`（不做任何合并），并 `b''.join` 排空 body。完整测试套件 381 项全部通过，其中 `test/test_mdict.py` 与 `test/test_wsgi.py` 的 47 项覆盖本分析涉及的既有契约。

| 场景 | 写入操作序列 | 调用方单值读取 | `start_response` 原始头（仅列相关头） | 一致性判定 |
|---|---|---|---|---|
| 重复设置（三 API × 三拼写） | `['X-Merge']='first'` → `set_header('x_merge','second')` → `headers['X_MERGE']='third'` | `'third'`；`getall()==['third']` | `('X-Merge','third')` | ✅ 严格一致：替换语义下只有最后值存活 |
| 显式追加（含拼写归一） | `set_header('X-Multi','one')` → `add_header('x_multi','two')` → `headers.append('X_MULTI','three')` | `['X-Multi']=='three'`；`getall()==['one','two','three']` | 三个同名元组 `one/two/three`，顺序一致 | ✅ 单值=多值末位；`getall` 与线上元组 1:1 |
| 追加后单值回写（钩子折叠） | 两次 `add X-Collapse=v1/v2`；after_request 中 `response['X-Collapse']=response['X-Collapse']` | 回写前读到 `'v2'` | `('X-Collapse','v2')` | ⚠️ 读-改-写把 `v1` 折叠；调用方"以为"在透传，线上少一个值 |
| 返回全新 `HTTPResponse` | 全局 response 追加 `X-Lost×2`；`return HTTPResponse(headers=[('X-Fresh','f1'),('x_fresh','f2')])` | （路由内未读全局） | `('X-Fresh','f1'),('X-Fresh','f2')`；无 `X-Lost` | ⚠️ `apply` 换存储，全局头被孤儿化；返回对象自身的 pairs 多值保留 |
| 重定向 | 全局追加 `X-Redirect=r1/r2`；`redirect('/target')` | — | `('X-Redirect','r1'),('X-Redirect','r2'),('Location','http://127.0.0.1/target')`，状态 302 | ✅ `copy()` 保留多值 |
| 204 + 黑名单头 | `status=204`；`set Content-Length=42`；`add X-204=keep`；返回 `''` | 存储中 CL 仍可读 | 仅 `('X-204','keep')`，状态行 `204 No Content` | ⚠️ 发送期按 RFC 过滤，读取仍可见 |
| Cookie + 手工 Set-Cookie | `set_cookie('c1','v1')`、`set_cookie('c2','v2',path='/x')`、`add_header('Set-Cookie','manual=m')` | — | 顺序：手工 `manual=m` → `Content-Length` → 默认 CT → `c1=v1` → `c2=v2; Path=/x` | ⚠️ 两个通道、两种展开时机；多值本身完整 |
| 非 ASCII 头 | `add_header('X-Uni','öäü')` | `'öäü'` | `('X-Uni','Ã¶Ã¤Ã¼')`（latin1 映射），还原后 `öäü` | ✅ 编码投影可逆，语义一致 |
| 生成器延迟设置 | 首个 yield 后 `add_header('X-Late','late')` | 迭代后 `get_header` 仍为 `'late'` | 无 `X-Late` | ❌ 时序差异：晚于 `start_response` |
| 挂载原始 WSGI 应用 | 子应用 `start_response` 传 `X-Mounted: a/b`、`X-Other: z` | — | `('X-Mounted','a'),('X-Mounted','b'),('X-Other','z')` | ✅ 挂载包装逐元组 `add_header`，多值保留 |
| 挂载 Bottle 子应用 | 子应用追加 `X-Multi a/b`、`X-Uni öäü`、两个手工 Set-Cookie | — | `X-Multi`×2；`X-Uni` 可逆；Set-Cookie×2 | ✅ 跨边界多值与编码均保留 |
| 下游逗号合并视图 | 对 `/append` 原始元组做 `{k: ', '.join(vs)}` | — | `{'X-Multi': 'one, two, three'}` | ℹ️ 合并是下游投影；Bottle 线上仍是三个独立字段 |

---

## 7. 一致性是如何保证的

调用方看到的单值与客户端收到的多值之所以在大多数路径下"说的是同一件事"，依赖四个不变量：

1. **单一事实源**：读取接口与发送接口都访问同一个 `_headers[name]` 列表（`response.headers` 只是别名视图）。不存在"读取表"和"发送表"两份数据，因此没有同步漂移的可能。
2. **统一的末位契约**：所有单值读取都是 `list[-1]`；而追加序中最后一个值正是列表末位，也是 `headerlist` 对该名展开的**最后一个线上元组**。于是 `response['X']` 的值 == 同名头最后一个线上字段的值。
3. **`getall` 与发送展开同构**：`headers.getall(name)` 返回的列表（经 `_hkey` 归一后的同一个桶）与 `headerlist` 中 `name` 对应的元组序列在**数量、顺序、原值**上 1:1（差异仅在第 5 节的状态码过滤与值编码两个投影层）。插件/钩子若需要"预览将发送什么"，应直接用 `response.headerlist` 或 `response.headers.allitems()`。
4. **名称归一化在读写两侧对称**：`_hkey` 把大小写、`_`/`-`、空白差异收敛为同一规范键；发送时复用规范名，请求侧 `_ekey` 做反向映射。任何拼写的读写都不会意外分裂成两个桶。

文档层面的契约也与此一致：`docs/tutorial.rst:394-406` 明确 `set_header` 用于"每个名字只发一个"的常规头，`add_header` 用于"允许重复出现"的特殊头（并以 `Set-Cookie` 为例）；`HeaderDict` 的替换默认与 `MultiDict` 的追加默认则在 `test/test_mdict.py` 中固化。

---

## 8. 差异与陷阱清单（什么时候单值与多值会分叉）

按"是否丢数据"和"发生阶段"排序：

1. **【设计内】末位读取 vs 全量发送**：追加 N 个值后，单值调用方只见第 N 个，客户端收到 N 个字段。这是本分析主题的核心分工，不是 bug；但调用方若误以为 `response['X']` 代表"这个头的全部内容"，就会在日志、缓存键、条件判断中漏掉旧值。需要全量时用 `getall`/`allitems`/`headerlist`。
2. **【折叠】单值读-改-写**：`response['X'] = response['X']`、`set_header(name, response[name])`、`response.headers['X'] = response.headers['X']` 都会把多值桶替换为 `[最后值]`。探针 `/collapse` 已在真实 after_request 钩子中复现：两个追加值经一次回写后线上只剩 `v2`。
3. **【折叠】用单值集合 API 复制头**：`dict(response.headers)`、`HeaderDict(response.headers.items())`、`list(response.headers.items())` 携带的都是末位值；`keys()` 中重复名只出现一次。需要复制多值时应遍历 `response.headerlist` 并逐个 `add_header`，或用 `Response.copy()`（它复制完整列表，`bottle.py:1642`）。
4. **【入口语义不对称】构造方式决定是否保留重复**：`Response(headers=[(n,v),...])` 经 `add_header` 保留成对重复；而 `HeaderDict([(n,v),...])`、`HeaderDict.update(pairs)`、`Response(headers={...})`（dict 本身无重复键）以及一切 `__setitem__` 式赋值走替换。混用两套 API 是"我明明加了两个头为什么只有一个"的常见原因。
5. **【存储替换】返回/抛出 `HTTPResponse` 会整体换头表**：`apply` 是引用替换（`bottle.py:1912-1917`）。在全局 `bottle.response` 上设置的头，若随后 `return HTTPResponse(...)` / `raise HTTPResponse(...)` 且该对象不是从全局 response `copy()` 而来，这些头不会上线（探针 `/return-fresh`）。`redirect()` 之所以安全，正是因为它先 `response.copy(cls=HTTPResponse)`（`bottle.py:2707`）。编写自定义响应/异常时应沿用这一模式，或把需要的头显式传入 `HTTPResponse(headers=...)`（pairs 形式可保留多值）。
6. **【发送过滤】状态码黑名单**：204/304 下 `bad_headers` 中的头仍在存储和单值读取中，但被 `headerlist` 整桶剔除，默认 Content-Type 也不补。做"响应头审计"的代码若只看 `response` 而不看 `headerlist`，会误判线上内容。
7. **【发送注入】默认 Content-Type 不可在读取口见到**：未显式设置时 `response.content_type` 为 `''`、`response['Content-Type']` 抛 `KeyError`，而线上必有 `text/html; charset=UTF-8`（除非 204/304 或已显式设置）。
8. **【编码投影】非 ASCII 的中间形状**：调用方持有的是 Unicode；WSGI 元组里是 UTF-8 字节按 latin-1 映射的字符串。合规服务器还原后与原值一致；但如果有自定义 `start_response` 桩或中间件把元组值当 latin-1 文本直接记录/比较（本仓 `test/tools.py` 的 `assertHeader` 就要求测试者自己先做 `.encode('utf8').decode('latin1')`），会看到"乱码"。挂载路径会经 `_wsgi_recode` 再归一。
9. **【通道顺序】Cookie 罐与手工 Set-Cookie 分离**：罐 cookie 在 `headerlist` 最后追加，手工 `Set-Cookie` 在 `_headers` 循环中按插入序展开；二者相对顺序不固定于"调用顺序"，且 `Content-Length`/默认 CT 可能插在中间。HTTP 允许同名字段以任意顺序出现，语义无碍，但依赖精确头序的测试/签名（极少见）需注意。
10. **【时序】`start_response` 之后的修改不上线**：尤其是生成器在后续 chunk 中才设置头的写法（探针 `/late`）。所有响应头必须在 `Bottle.wsgi` 调用 `start_response` 之前进入 `_headers`；对生成器路由，安全位置是第一个 `yield` 之前（Bottle 会预取首块）或在 `after_request` 钩子中。
11. **【下游合并】客户端/测试桩可能把多字段逗号合并**：Bottle 发送的是多个独立元组，但 `test/tools.py:96-101` 的桩把同名头 `name.title()` 后用 `', '` 拼接；许多 HTTP 客户端库、代理和 WSGI 中间件也会做类似合并。对可逗号列表化的头（如 `Cache-Control`、`Accept-Encoding`、`X-Forwarded-For`）合并后语义等价；对 `Set-Cookie` 等不可合并的头则必须保留多字段——这也是 Bottle 始终逐元组发送、不在框架层合并的原因。
12. **【整桶删除】`del`/`filter` 不分值**：删除规范名会移除该名下全部值；若只想删其中一个旧值，需要操作 `getall()` 返回的活列表（`remove`/切片）后保证列表非空，或重新 `replace` 为目标列表。
13. **【请求侧类比】入站重复头在 multipart 部件上的折叠**：`_MultipartPart.finish_header` 用 `HeaderDict(self.headerlist)` 构造部件头（`bottle.py:3337-3341`），而 `HeaderDict(pairs)` 是替换语义，所以部件的 `part.headers['X']` 只保留同名最后一个值；原始 `part.headerlist` 仍保留全部对。这与响应侧是同一套"单值投影 + 原始多值列表"设计，分析响应头合并时可作为旁证。

---

## 9. 实践准则：同时满足"单值可读"与"多值可传"

1. **常规头用单值 API**：`response.set_header('Name', value)` 或 `response['Name'] = value`；读取用 `response.get_header('Name')` / `response['Name']`，接受"最后值"语义。
2. **需要同名多字段上线时，从一开始就用追加通道**：`response.add_header('Name', v1)`、`response.add_header('Name', v2)`（或 `response.headers.append(...)`）；构造响应对象时用 `headers=[('Name', v1), ('Name', v2)]` 列表对。
3. **需要核验/改写全部值时走多值投影**：`response.headers.getall('Name')`（注意是活列表）、`response.headers.allitems()`，或直接以 `response.headerlist` 为准做审计；**不要**把单值读取的结果再经单值写回（会折叠）。
4. **钩子/插件复制或透传响应头时**，基于 `headerlist` 逐元组 `add_header`，或使用 `response.copy()`；若钩子要修改某个多值头，操作 `getall()` 列表后如需收敛再显式 `replace`。
5. **返回 `HTTPResponse`/抛出自定义响应时**，若想保留在全局 `response` 上已做的设置，先 `response.copy(cls=HTTPResponse)`（仿 `redirect`），或把所有头（含重复对）放进构造参数。
6. **Set-Cookie 一律用 `set_cookie`**（获得属性、签名、大小校验与正确展开）；确需手工多个 `Set-Cookie` 时用 `add_header`，并知道它们与 cookie 罐的展开顺序不同。
7. **不要依赖调用时的名称拼写**：线上名称恒为 `_hkey` 规范形（Title-Case、连字符）；需要精确线名的场景以 `response.headerlist` 为准。
8. **把头部设置放在第一个 body chunk 之前**（handler 体前部、`after_request` 钩子、或返回前构造的 `HTTPResponse`）；不要在生成器后续迭代中设置头。
9. **测试多值传输时直接捕获 WSGI `headerlist` 原始元组**，不要用 `test/tools.py` 那种逗号合并后的 `result['header']` 断言重复头；对 `Set-Cookie` 应断言元组序列或按独立字段解析。

---

## 10. 验证复现说明

- 基线测试：`python3 -m pytest test/ -q` → `381 passed`（含 `test/test_mdict.py` 4 项、`test/test_wsgi.py` 全部）。
- 行为探针以 stdin heredoc 运行，**未在仓库中创建脚本或修改文件**；探针覆盖：`_hkey/_hval` 拼写表与控制字符拒绝、`HeaderDict` 五种读取投影、`BaseResponse` 写入/`headerlist`/204/304/Unicode/Cookie/删除/拷贝、9 条端到端路由（含 after_request 折叠钩子、`HTTPResponse` 替换、`redirect`、生成器时序、cookie、204、WSGI 挂载、Bottle 子应用挂载）。文中所有引用的输出均来自该探针的真实运行。
- 本文为静态分析 + 行为验证报告，**未对 `bottle.py` 做任何改动**；工作区中新增的文件仅有本文档。

---

## 附录 A：代码位置索引

| 主题 | 位置 |
|---|---|
| `_wsgi_recode`（PEP-3333 latin1 ↔ UTF-8/surrogateescape） | `bottle.py:106-110` |
| `_hkey`（名称归一化 + 控制字符校验 + 缓存） | `bottle.py:1557-1562` |
| `_hval`（值 Unicode 化 + 控制字符校验） | `bottle.py:1565-1569` |
| `HeaderProperty`（`content_type`/`content_length`/`expires`） | `bottle.py:1572-1587`, `1747-1752` |
| `BaseResponse` 存储与构造（pairs 走 `add_header`） | `bottle.py:1590-1634` |
| `Response.copy`（列表浅拷贝） | `bottle.py:1636-1648` |
| `Response.headers`（HeaderDict 别名视图） | `bottle.py:1689-1695` |
| Response 单值读写/删除/`get_header` | `bottle.py:1697-1712` |
| `set_header` / `_setdefault_header` / `add_header` | `bottle.py:1714-1724` |
| `headerlist`（发送投影：展开/过滤/编码/默认 CT/cookie） | `bottle.py:1731-1745` |
| 状态码头黑名单 `bad_headers` | `bottle.py:1601-1608` |
| `set_cookie` / `delete_cookie` | `bottle.py:1761-1847` |
| `LocalResponse` 线程本地存储与全局 `response` | `bottle.py:1884-1894`, `4531` |
| `HTTPResponse.apply`（存储引用替换） | `bottle.py:1901-1917` |
| `HTTPError` | `bottle.py:1920-1932` |
| `MultiDict`（末位读取、追加、`getall`、`allitems`） | `bottle.py:2051-2126` |
| `HeaderDict`（大小写不敏感 + 替换默认 + 追加） | `bottle.py:2159-2195` |
| `WSGIHeaderDict._ekey`（`-`→`_`/`HTTP_` 反向映射） | `bottle.py:2197-2238` |
| `Bottle._handle`（`response.bind()`、apply、钩子、错误落盘） | `bottle.py:939-978` |
| `Bottle._cast`（Content-Length 默认、str 编码、HTTPResponse/Error apply） | `bottle.py:980-1051` |
| `Bottle.wsgi`（`start_response(..., response.headerlist, ...)`） | `bottle.py:1053-1087` |
| 挂载 WSGI 应用的头合并包装（逐元组 `add_header`） | `bottle.py:681-709` |
| `mount` / `_mount_app` | `bottle.py:711-758` |
| `abort` / `redirect`（copy + Location + 抛出） | `bottle.py:2697-2711` |
| multipart 部件头 `HeaderDict(self.headerlist)` | `bottle.py:3337-3341` |
| 文档契约（set_header vs add_header） | `docs/tutorial.rst:392-406` |
| 测试：HeaderDict 替换/追加/大小写 | `test/test_mdict.py:32-47` |
| 测试：204/304 头过滤、UTF-8 头、cookie 多值、生成器头时序 | `test/test_wsgi.py:52-171, 144-156` |
| 测试桩：重复头逗号合并视图 | `test/tools.py:91-101, 158-171` |

---

*本分析文档由 AI 助手（Claude Code，模型 `auto_model/urm` 路由的 Claude 模型）在人工任务要求下生成，所引代码行为均经实际运行验证；按仓库 `AGENTS.md` 要求，本文档贡献以公有领域（Public Domain）方式许可。文档仅为分析产物，未包含对框架源码的修改。*
