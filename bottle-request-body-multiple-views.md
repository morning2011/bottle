# Bottle 请求体多视图状态追踪：raw、表单、JSON 的读取顺序与“流已被消费”的可见性

- 仓库快照：`bottle.py` 单文件版 Bottle **0.14-dev**，提交 `4bf4816ab20852a333c72a535b8b8579b4043522`（*fix: Avoid certain charsets when decoding untrusted input*）
- 运行环境：Python 3.12.3 / Linux；探针以 `python3 -I` 运行于仓库外临时目录，通过 `sys.path` 导入本仓库 `bottle.py`
- 验证方式：源码静态追踪（下文行号均对应当前工作区 `bottle.py`）+ 可复现实证探针（6 种调用顺序 × 3 种 Content-Type、句柄游标实验、中间件预读实验、端到端 WSGI 调用、大 body 实验）+ 既有测试（`test/test_environ.py` 75 passed；`test/test_app.py` + `test/test_wsgi.py` 44 passed）
- 最后更新：2026-12-06

---

## 0. 结论速览（TL;DR）

1. **Bottle 的三个视图不是三条独立的流读取路径，而是同一请求体的三层状态**：一次性消费的 WSGI 原始流 `environ['wsgi.input']` → 首次访问 body 时被完整抽干并替换为一个**可 seek 的共享缓冲**（`BytesIO`，超过 `MEMFILE_MAX=102400` 字节则为 `NamedTemporaryFile`），缓存于 `environ['bottle.request.body']` → 各解析视图（`POST`/`forms`/`files`/`json`/`params`）再以 `DictProperty` 把解析结果各自缓存进同一个 `environ` 字典。

2. **只要通过 Bottle 的属性入口访问（`request.body` / `request.forms` / `request.json` 等），调用顺序不改变任何视图的可见内容**：公共 `Request.body` 属性（`bottle.py:1323-1331`）**每次属性访问都对共享缓冲执行 `seek(0)`**；`json` 与非 multipart 的 `POST` 都经由 `_get_body_string()` → `self.body.read(...)`（内部先 rewind）；multipart 的 `POST` 把 `self.body`（同样先 rewind）交给 `_MultipartParser`。因此六种排列（R→F→J 的全部 6 个置换）下，每个视图返回的值完全一致（见 §4 实测矩阵）。

3. **“调用顺序暴露输入流是否已被消费”发生在两个绕过 rewind 机制的边界上**：
   - **共享句柄只有一个游标**。`f = request.body` 拿到的就是那个共享缓冲对象本身（`f is environ['bottle.request.body'] is environ['wsgi.input']`）。属性访问 `request.body` 会 seek，但**之后对返回句柄的 `f.read()` 不会再 seek**。一次完整读取后游标停在 EOF（= 体长度），此后 `f.read()` 或直接 `environ['wsgi.input'].read()` 返回 `b''`；而重新写 `request.body.read()`（一次新的属性访问）又会得到完整字节。实证见 §6.1。
   - **原始 `wsgi.input` 在 Bottle 物化前若已被别人读过**（WSGI 中间件、测试脚手架、上游服务器包装），Bottle 的 `_body` 只会从当前游标按 `Content-Length` 读剩余字节，并把这个**截断后的缓冲**安装为新的 `wsgi.input`。此后 raw/表单/JSON 三个视图看到的都是截断体：raw 少了前缀、JSON 报 400、表单解析出畸形“幻影字段”，且无法通过任何 Bottle 视图找回已被预读的字节。实证见 §6.2（含端到端中间件复现）。

4. **Content-Type 决定解释方式，且视图缓存会把“首次解释结果”冻结在 `environ` 中**：
   - `request.json` 仅对 `application/json` / `application/json-rpc`（忽略参数与大小写）解析；其他类型直接返回 `None`，**并且这个 `None` 也会被缓存**（`DictProperty` 无条件存值，`bottle.py:179-183`）。非 JSON 类型下首次访问 `request.json` **完全不触碰流**（不建立 `bottle.request.body`，`wsgi.input` 仍是原始对象）。
   - `request.POST` 对一切非 `multipart/` 类型（**包括 `application/json`**）走 `application/x-www-form-urlencoded` 快路径（`bottle.py:1351-1357`）。因此把 JSON 正文当表单读时，整个 JSON 文本会被 `_parse_qsl`（`bottle.py:2941-2950`）切成**一个键值对**：不含 `=` 时键是整段 JSON、值为 `''`；含 `=` 时在第一个 `=` 处被劈成畸形键/值（见 §4.1）。
   - 解析抛异常（如非法 JSON → 400、超大 → 413）时 `DictProperty` 的赋值不发生，**结果不缓存**，下次访问会重新从已 rewind 的缓冲读取并重试（§6.3）。

---

## 1. 代码地图：四个入口与三个缓存层

所有逻辑都在单文件 `bottle.py` 的 `BaseRequest`（`bottle.py:1107` 起）中。

| 视图（用户视角） | 定义位置 | 描述符 / 缓存键（environ） | 读取的下层状态 |
|---|---|---|---|
| Raw：`request.body`（属性，返回文件对象） | `bottle.py:1323-1331` | 普通 `@property`；内部访问 `self._body` | 共享 SPOOL，且**每次访问 `seek(0)`** |
| Raw 物化器：`request._body` | `bottle.py:1292-1311` | `@DictProperty('environ','bottle.request.body', read_only=True)` | 首次调用消费原始 `wsgi.input`，生成 SPOOL 并**替换 `environ['wsgi.input']`** |
| 字节读取助手：`_get_body_string(maxread)` | `bottle.py:1313-1321` | 无缓存 | `self.body.read(maxread+1)`；`Content-Length` 超限或实读超限抛 `HTTPError(413)` |
| 表单：`request.forms` | `bottle.py:1202-1212` | `DictProperty` → `bottle.request.forms` | 遍历 `self.POST.allitems()`，剔除 `FileUpload` |
| 表单+文件：`request.POST` | `bottle.py:1342-1374` | `DictProperty` → `bottle.request.post` | 非 multipart：`_get_body_string` + `_parse_qsl`；multipart：`_MultipartParser(self.body, …)` |
| 文件：`request.files` | `bottle.py:1225-1235` | `DictProperty` → `bottle.request.files` | 从 `self.POST` 中筛 `FileUpload` |
| 合并参数：`request.params` | `bottle.py:1214-1223` | `DictProperty` → `bottle.request.params` | `query` + `forms`（同名时 forms 覆盖 query） |
| 查询串：`request.GET` / `request.query` | `bottle.py:1190-1200`（`GET = query` 在 `1340`） | `DictProperty` → `bottle.request.query` | 仅解析 `QUERY_STRING`，**与请求体无关** |
| JSON：`request.json` | `bottle.py:1237-1254` | `DictProperty` → `bottle.request.json` | Content-Type 闸门后 `_get_body_string(MEMFILE_MAX)` + `json_loads`；失败抛 400 |
| 流分帧：`_iter_body` / `_iter_chunked` | `bottle.py:1256-1290` | — | 按 `Content-Length` 或 chunked 编码从原始流取字节 |
| 表单解码：`_parse_qsl` | `bottle.py:2941-2950` | — | 先按 `&` 切，再按**第一个** `=` 切；无 `=` 补空值；`+`→空格、percent-decode |
| Multipart 解析器：`_MultipartParser` | `bottle.py:3154-3272` | — | 从共享 SPOOL 按 `Content-Length` 预算逐行解析；`parse()` 是只能消费一次的生成器 |

缓存机制本身：`DictProperty.__get__`（`bottle.py:179-183`）——

```python
def __get__(self, obj, cls):
    if obj is None: return self
    key, storage = self.key, getattr(obj, self.attr)   # storage 就是 request.environ
    if key not in storage: storage[key] = self.getter(obj)
    return storage[key]
```

即：**每个视图是“按 environ 键惰性计算一次”的缓存**；计算结果（包括 `None`、空 `FormsDict`）无条件写入；getter 抛异常则写不进去。`BaseRequest.__init__`（`bottle.py:1121-1126`）还会写入 `env['bottle.request'] = self`，所以 Bottle 全局 `request`  LocalProxy 与手动构造的 `BaseRequest(env)` 是同一实例、同一批缓存。

---

## 2. 状态关系模型

### 2.1 三层状态与数据流

```
                        单个 WSGI 请求的 environ (dict)
┌──────────────────────────────────────────────────────────────────────────────┐
│  Layer 0  原始 WSGI 输入流  environ['wsgi.input']                            │
│           （服务器流 / 测试 BytesIO；语义上一次性、游标只前进）                │
│                          │  首次触达 body 时由 _body 物化器完整读取           │
│                          ▼                                                  │
│  Layer 1  共享可 seek 缓冲 SPOOL                                             │
│           · 小体: io.BytesIO            （≤ MEMFILE_MAX = 102400 字节）      │
│           · 大体: tempfile._TemporaryFileWrapper (NamedTemporaryFile)        │
│           · 缓存键: environ['bottle.request.body'] （_body 描述符）          │
│           · 物化结束时执行 environ['wsgi.input'] = SPOOL  ← 同一对象         │
│           · Request.body 属性每次访问都 SPOOL.seek(0) 后返回 SPOOL           │
│                          │                                                  │
│        ┌─────────────────┼──────────────────────────┬─────────────────────┐ │
│        │                 │                          │                     │ │
│  Layer 2  视图解析缓存（全部是 environ 里的独立键，互不失效）                │ │
│        │                 │                          │                     │ │
│  json getter      _get_body_string()          POST getter                │ │
│  ctype 闸门       self.body.read(n+1)         ┌────┴─────┐                 │ │
│  → env[          （self.body 属性已 seek0）   │非 multipart│ multipart      │ │
│   'bottle.       │                          │_parse_qsl │ _Multipart      │ │
│    request.json']│                          ▼           │ Parser(SPOOL)   │ │
│  (None 也缓存)   │                     env['bottle.      │                 │ │
│                  │                      request.post']  │                 │ │
│                  │                          ├─▶ forms  ── env[...forms]   │ │
│                  │                          └─▶ files  ── env[...files]   │ │
│  query ◀── QUERY_STRING（不碰 body）── env['bottle.request.query']           │ │
│  params ◀── query + forms ─────────── env['bottle.request.params']          │ │
│                                                                             │ │
│  旁路消费者：用户代码持有的 f = request.body；或直接读 environ['wsgi.input']  │ │
│             —— 与 SPOOL 是同一对象，共享同一个文件游标（§6.1）               │ │
└──────────────────────────────────────────────────────────────────────────────┘
```

### 2.2 视图之间的依赖边

- `request.forms` → `request.POST`（首次访问 forms 会顺带建立 `bottle.request.post` 缓存）。
- `request.files` → `request.POST`（同上）。
- `request.params` → `request.query` + `request.forms`（进而 → `POST`）。
- `request.json` **不依赖** `POST`/`forms`，直接读 Layer 1 SPOOL。
- `request.POST`（两种编码）与 `request.json` 都依赖 `request.body` 属性提供的“seek0 后的 SPOOL”。
- 所有缓存键都挂在 `environ` 上：**用同一个 environ 再构造一个 `BaseRequest` 会命中全部已有缓存和同一个 SPOOL**（已实测：`r2.json is r1.json` 为 `True`，`r2.body is r1.body` 为 `True`）；换一个新 environ 才会重新解析。

### 2.3 游标（cursor）状态规则

| 操作 | 是否对 SPOOL `seek(0)` | 读取后游标 | 同一对象再读的结果 |
|---|---|---|---|
| 首次 `_body` 物化 | 物化器末尾 `seek(0)`（`bottle.py:1310`） | 0（随后 body 属性再 seek 一次） | — |
| `request.body`（仅属性访问） | 是（`bottle.py:1330`） | 0（尚未读） | 返回 SPOOL |
| `request.body.read()` | 是（属性 getter 内） | EOF（或读到的位置） | 下一次**属性访问**重新 seek |
| `f = request.body; f.read()` | 仅 `f = ...` 那次属性访问 seek | EOF | 再 `f.read()` → `b''` |
| `request.json`（JSON ctype，小体） | 是（经 `self.body`） | EOF（`read(102401)` 读完全部） | 再次 `request.json` 命中缓存，不碰游标 |
| `request.json`（非 JSON ctype） | **不碰 SPOOL** | 原始流不变 | 缓存 `None` |
| `request.POST`/`forms`（urlencoded 快路径） | 是 | EOF | 再次访问命中缓存 |
| `request.POST`（multipart） | 是（`self.body` 传参时） | 解析耗尽 `Content-Length` 预算后 = 体长度（实测 277/277） | 缓存命中；但 `FileUpload.file` 是**每个 part 独立的文件对象**，其游标另算（§6.4） |

---

## 3. 每种访问之后“可见什么”（语义清单）

### 3.1 Raw 视图：`request.body`

- 第一次访问 `request.body` 属性会触发 `_body`：从 `environ['wsgi.input'].read` 绑定的原始流，按 `_iter_body`（`maxread = content_length`，`bottle.py:1256-1262`）或 `_iter_chunked` 逐块读入内存/临时文件；随后 **`environ['wsgi.input']` 被替换为该 SPOOL**，并返回它（已定位到 0）。
- 之后每次 `request.body` 属性访问都只是 `self._body.seek(0)` 并返回同一 SPOOL（docstring 原话：*“Accessing this property for the first time reads and replaces the `wsgi.input` environ variable. Subsequent accesses just do a `seek(0)`”*，`bottle.py:1325-1329`）。
- 因此 `request.body.read()` 任意次都返回**完整且逐字节相同**的原始请求体（既有测试 `test_body` 连续四次 `read()`/`read(3)`/`readline()` 均得到 `b'abc'`；`test_body_noclose` 验证 `request.POST` 之后 `request.body.read()` 仍为原串且句柄未被关闭）。
- 截断语义：非 chunked 时最多读取 `Content-Length` 字节——测试 `test_tobigbody` 中流里写了 1024 个 `x` 但 `CONTENT_LENGTH=42`，raw 只可见 42 字节。`CONTENT_LENGTH` 缺失时 `content_length` 返回 -1（`bottle.py:1437`），`_iter_body` 的 `max(0, -1)=0`，**body 为空**。
- 体积阈值：累计超过 `MEMFILE_MAX`（102400）后改用 `NamedTemporaryFile(mode='w+b')`，实测类型为 `_TemporaryFileWrapper` 且 `hasattr(f,'fileno')` 为真；raw 读取不受 413 限制（实测 102410 字节完整可读）。

### 3.2 表单视图：`request.forms`（以及 `request.POST` / `request.files`）

- `request.forms` 返回一个**新建并缓存**的 `FormsDict`，内容是 `POST.allitems()` 中所有非 `FileUpload` 项；重复访问返回同一对象（实测 `f1 is f2`）。
- `request.POST` 是 forms+files 的超集：
  - **Content-Type 不是 `multipart/` 开头**（含缺失、空串、`application/json`、`text/plain` 等）：统一按 urlencoded 处理——`_get_body_string(MEMFILE_MAX).decode('utf8','surrogateescape')` 后 `_parse_qsl(body, 'utf8')`。注意这条路径**不看 Content-Type 里的 charset 参数**，固定 UTF-8 解码。
  - **`multipart/form-data`**：必须有 `boundary`，否则 `MultipartError`；用 `_MultipartParser` 解析，普通字段进 `post[name]=str`，文件部件进 `post[name]=FileUpload(part.file, name, filename, headerlist)`；`request.forms` 只见普通字段，`request.files` 只见上传文件（实测 §4.3 的 multipart 载荷：forms = `field1=value1, field2=value2`；files = `up → f.txt`，部件内容 `hello-file`）。multipart 的 charset 走 `_safe_charset()` 白名单（即最近一次提交 `4bf4816` 的加固点）。
- 大小保护：urlencoded 路径受 `_get_body_string` 的 102400 上限约束，`Content-Length` 超限直接 **413**（实测 102410 字节 urlencoded 体访问 `request.forms` → `HTTPError 413`）；multipart 路径另有 `mem_limit/memfile_limit` 等解析器内限制。

### 3.3 JSON 视图：`request.json`

- 闸门：`CONTENT_TYPE` 小写、按 `;` 取首段，属于 `application/json` 或 `application/json-rpc` 才解析（`bottle.py:1245-1246`）；实测 `application/json; charset=UTF-8` 与 `application/json-rpc` 均正常。
- 解析路径：`_get_body_string(MEMFILE_MAX)` → 空体返回 `None`（`test_json_empty` 对空 environ 亦为 `None`）；否则 `json_loads(b)`（即 `json.loads(touni(s))`，`bottle.py:101`）；`ValueError/TypeError` → `HTTPError(400, 'Invalid JSON')`。
- 大小保护：`Content-Length > 102400` 或实读超过 102400 → 413（`test_json_tobig` 与本报告 §6.4 实测一致）。
- 非 JSON 类型：**返回 `None` 且缓存 `None`，全程不读流**——若它是请求中第一个被访问的视图，之后的状态快照里只有 `bottle.request.json` 一个新键，`bottle.request.body` 尚不存在，`environ['wsgi.input']` 仍是原始 `BytesIO`（见 §4.3 矩阵中 J 打头的两行）。

---

## 4. 核心实测：同一 JSON 请求体，raw → 表单 → JSON 的六种顺序

### 4.1 被测载荷（两种）

**载荷 P60（含一个 `=`，用于展示切分畸变）**，Content-Type: `application/json`，`Content-Length: 60`：

```text
{"name": "bottle", "n": 42, "tags": ["a", "b"], "eq": "x=y"}
```

**载荷 P47（典型 JSON，不含 `=`）**，47 字节：

```text
{"name": "bottle", "n": 42, "tags": ["a", "b"]}
```

每个顺序都用**全新 environ + 全新 `BaseRequest`**，动作定义：

- `R` = `request.body.read()`（经公共属性入口）
- `F` = `request.forms`（读取 `allitems()`）
- `J` = `request.json`

### 4.2 每个视图在该请求上的可见内容（与顺序无关，六组实验逐一一致）

| 动作 | 访问后可见内容（实测原样） |
|---|---|
| `R` | `b'{"name": "bottle", "n": 42, "tags": ["a", "b"], "eq": "x=y"}'`（60 字节，完整） |
| `F`（P60） | `[('{"name": "bottle", "n": 42, "tags": ["a", "b"], "eq": "x', 'y"}')]` —— 整个 JSON 被当成一个 urlencoded  pair，在 JSON 内部唯一的 `=`（`"x=y"` 处）被 `split('=', 1)` 劈成键/值 |
| `F`（P47） | `[('{"name": "bottle", "n": 42, "tags": ["a", "b"]}', '')]` —— 没有 `=`，整段 JSON 成为**一个键**，值为空字符串 |
| `J` | `{'name': 'bottle', 'n': 42, 'tags': ['a', 'b'], 'eq': 'x=y'}`（P47 同理得到对应 dict；`json` 缓存对象两次访问同一 `id`） |

端到端经真实 Bottle WSGI 应用（路由 `POST /multi?order=...`，在路由内按顺序执行 R/F/J 并追加一次 `R2 = request.body.read()`）验证，六个顺序 `RFJ / RJF / FRJ / FJR / JRF / JFR` 全部返回 `200`，响应日志中每个视图的结果与上表完全相同，且**末尾的 R2 在任何顺序下都拿回完整原始 JSON 字符串**。例如 `order=JFR` 的响应：

```json
{"order":"JFR","log":[
  ["J", {"hello":"world","k":[1,2]}],
  ["F", [["{\"hello\": \"world\", \"k\": [1, 2]}", ""]]],
  ["R", "{\"hello\": \"world\", \"k\": [1, 2]}"],
  ["R2","{\"hello\": \"world\", \"k\": [1, 2]}"]
]}
```

（该端到端载荷为 `{"hello": "world", "k": [1, 2]}`，31 字节；F 同样把整段 JSON 当作单个键、空值。）

### 4.3 逐步状态矩阵：每一步之后 environ 里的缓存键

记号：`B`=`bottle.request.body`（SPOOL），`P`=`bottle.request.post`，`F`=`bottle.request.forms`，`J`=`bottle.request.json`。初始无任何 `bottle.request.*` 缓存（`bottle.request` 实例键除外）。

| 调用顺序 | 第 1 步之后 | 第 2 步之后 | 第 3 步之后 |
|---|---|---|---|
| **R → F → J** | R：`[B]`；SPOOL 即 `wsgi.input`；游标 60(EOF) | F：`[B, P, F]`（forms 内部先建 POST）；游标 60 | J：`[B, P, F, J]`；游标 60 |
| **R → J → F** | R：`[B]` | J：`[B, J]`（JSON 视图直接读 SPOOL，不经 POST） | F：`[B, J, P, F]` |
| **F → R → J** | F：`[B, P, F]` | R：键集合不变；`request.body` 属性 rewind 后读全 | J：`[B, P, F, J]` |
| **F → J → R** | F：`[B, P, F]` | J：`[B, P, F, J]` | R：键集合不变；raw 仍 60 字节完整 |
| **J → R → F** | J：`[B, J]`（JSON ctype 下 J 会物化 B） | R：`[B, J]`；raw 完整 | F：`[B, J, P, F]` |
| **J → F → R** | J：`[B, J]` | F：`[B, J, P, F]` | R：键集合不变；raw 完整 |

补充观测：

- 每一步后快照里 SPOOL 的 `tell()` 都是 `60`（小体完整读取后的 EOF 绝对位置）——**这正是“游标已被消费”的状态痕迹**，但因为下一个 Bottle 属性入口都会 `seek(0)`，值层面不受影响。
- 对照：把 Content-Type 换成 `application/x-www-form-urlencoded` 或 `multipart/form-data` 后，若 **J 排在第一位**，则第 1 步后状态是 `[J]`、**没有 B**，快照显示 `wsgi.input=BytesIO`（原始流未被替换）、游标记为 `-`；J 因 ctype 闸门直接返回 `None` 并缓存。之后 R/F 才物化 B。
- 无论何种顺序，`request.json` 的返回值在 P60 上始终是同一个解析 dict（缓存命中后不再次读流）；`request.forms`/`request.POST` 同理返回同一对象。

### 4.4 顺序无关性的根因

三个视图共享同一个 Layer 1 SPOOL，且**每个读路径的入口都把游标重置到 0**：

- R 走 `Request.body` property 的 `self._body.seek(0)`；
- J 与 urlencoded-POST 走 `_get_body_string()`，其中 `self.body.read(...)` 求值 `self.body` 时触发同一个 seek；
- multipart-POST 把 `self.body`（property 求值即 seek0）传入解析器。

加上 Layer 2 结果缓存，先访问的视图只“冻结”**它自己的解释结果**（且键互不覆盖），不会消耗掉后一个视图的输入。所以在属性入口这一层，题目所说的“调用顺序暴露流是否已被消费”**不会表现为视图内容缺失**；顺序真正产生可观察差异的地方是下一节的句柄/边界场景。

---

## 5. 另外两种 Content-Type 的顺序矩阵（实测摘要）

### 5.1 urlencoded 载荷 P29

正文（29 字节）：`a=1&b=two&cn=%E7%93%B6&empty=`，ctype `application/x-www-form-urlencoded`。

六种顺序下三个视图的可见内容均为：

- R：`b'a=1&b=two&cn=%E7%93%B6&empty='`（29 字节，任意顺序后再读仍完整）；
- F：`[('a','1'), ('b','two'), ('cn','瓶'), ('empty','')]`（percent-encoding 解码出“瓶”，空值保留）；
- J：`None`（缓存）。J 打头时不物化 SPOOL（状态 `[J]`、`wsgi.input` 仍是原 BytesIO），R/F 随后正常物化与解析。

### 5.2 multipart 载荷 M277

手写 boundary=`BOUNDARY123` 的三段报文（两个普通字段 + 一个文件 `up/f.txt`，文件内容 `hello-file`），共 277 字节，ctype `multipart/form-data; boundary=BOUNDARY123`。

六种顺序下：

- R：始终得到完整 277 字节原始 wire 报文（以 `b'--BOUNDARY123\r\nContent-Disposition: …'` 开头）；
- F：`[('field1','value1'), ('field2','value2')]`（文件部件被排除）；
- `POST` 全量：`field1='value1'`、`field2='value2'`、`up=FileUpload(filename='f.txt', name='up')`，其 `.file.read()` 得到 `b'hello-file'`；
- `request.files`：`[('up','f.txt', …)]`；
- J：`None`（multipart 不在 JSON 闸门内；J 打头同样只写 `[J]`、不碰流）；
- multipart 解析完成后共享 SPOOL 游标 = 277（EOF），但 `r.body.read() == M277` 为 `True`（属性入口 rewind）。

> 附带的同类游标现象：`FileUpload.file` 是每个部件各自的文件对象（小部件为 `BytesIO`）。探针中先在 `POST` 遍历里对 `up` 执行了 `v.file.read()`（得到 `b'hello-file'`），随后在 `request.files` 里再次 `v.file.read()` 得到 `b''`——**部件句柄同样有“一次性游标”语义**，需要 `seek(0)` 才能重读文件内容。这与主 SPOOL 的规则一致，只是作用域在单个上传部件。

---

## 6. “顺序暴露消费状态”的四个边界实验（关键证据）

### 6.1 实验 A：持有 raw 句柄跨视图读取 —— 同一游标被各视图依次挪动

JSON P60 请求，严格按下面的代码时序操作（实测输出照录）：

```python
f = request.body                 # f is env['bottle.request.body'] is env['wsgi.input'] → True
f.read()                         # #1 → 60 字节完整 JSON；游标 60(EOF)
request.json                     # → 解析出 dict；内部 seek0+读全，结束时游标仍 60
f.read()                         # #2 → b''          ← 同一句柄，游标停在 JSON 读完的 EOF
request.body.read()              # → 60 字节完整 JSON  ← 新的属性访问触发 seek(0)
env['wsgi.input'].read()         # → b''             ← wsgi.input 就是同一 SPOOL，上一行整读後在 EOF
request.forms                    # → 幻影单键对；读取后游标 EOF
f.read()                         # #3 → b''          ← forms 的读取把同一游标留在 EOF
f.seek(0); f.read()             # → 60 字节完整 JSON
```

**解读**：`request.body` 作为属性的“每次访问 seek0”只保护**经过属性描述符的访问**。一旦调用方把返回的 SPOOL 存入变量 `f`，`f.read()` 就是普通文件对象调用，Bottle 不再干预；此后 `request.json`/`request.forms` 内部的 rewind+整读会把这个**共享游标**重新推到 EOF，于是通过旧句柄的下一次读取立即暴露“流已被消费”。反过来，每次都写 `request.body.read()`（而非 `raw = request.body; raw.read()`）则始终安全。

### 6.2 实验 B：Bottle 之前原始流已被预读 —— 三个视图集体看到截断体

**B1（直接构造 `BaseRequest`，urlencoded P29，先从原始 `wsgi.input` 读 3 字节 `b'a=1'`，再构造请求）**：

```text
预读字节 -> b'a=1'；原始流游标位于 3（CONTENT_LENGTH 仍为 29）
F request.forms -> [('b','two'), ('cn','瓶'), ('empty','')]     # 前缀 a=1 已丢失
R request.body  -> b'&b=two&cn=%E7%93%B6&empty='  (26 字节)    # SPOOL 只含剩余 26 字节
J request.json  -> None                                          # ctype 非 JSON，闸门先行
```

`_body` 的 `_iter_body` 以 `content_length=29` 为上限、从**当前游标 3** 起读，读到 EOF 只得 26 字节；物化器把这个截断 `BytesIO` 安装为新的 `wsgi.input`，此后所有视图都基于截断体工作。开头残留的 `&` 被 `_parse_qsl` 的 `if not pair: continue` 跳过，所以表单恰好少了 `a` 字段而其余正常——非常隐蔽。

**B2（JSON P60，预读 10 字节 `b'{"name": "'`），顺序 R→J→F**：

```text
R -> 50 字节: b'bottle", "n": 42, "tags": ["a", "b"], "eq": "x=y"}'
J -> HTTPError 400 Bad Request: Invalid JSON      # 剩余片段不是合法 JSON
F -> [('bottle", "n": 42, "tags": ["a", "b"], "eq": "x', 'y"}')]
```

**B3（真实 WSGI 中间件端到端）**：一个 `PreReadMW` 中间件在调用 Bottle 应用前 `env['wsgi.input'].read(12)`（读走 `b'{"hello": "w'`，31 字节载荷的前 12 字节），路由内以 `RJF` 顺序访问并追加 R2，响应 `200`，日志为：

```json
{"order":"RJF","log":[
  ["R", "orld\", \"k\": [1, 2]}"],
  ["J", "HTTPError 400 Bad Request"],
  ["F", [["orld\", \"k\": [1, 2]}", ""]]],
  ["R2","orld\", \"k\": [1, 2]}"]
]}
```

末尾的 R2 与 R 同样是截断片段——**Bottle 的 rewind 只能回到它自己物化出的 SPOOL 起点（即第 12 字节之后），无法恢复中间件已从原始流取走的前缀**。这正是题目所指“调用顺序暴露输入流是否已被消费”在真实部署中的形态：任何在 Bottle 之前读取 `wsgi.input` 却没有把缓冲后的可 seek 对象重新放回 `environ['wsgi.input']` 的组件（鉴权中间件、日志/审计中间件、请求体签名校验、测试工具），都会让后续 raw/表单/JSON 视图按“残缺请求”工作，且错误现象随 Content-Type 表现为字段缺失、JSON 400 或表单畸形。

### 6.3 实验 C：非法 JSON 时异常路径不缓存，可重复重试

载荷 `b'{"name": "oops", broken'`（23 字节，ctype `application/json`）：

```text
J #1 -> 抛出 HTTPError(400, 'Invalid JSON')
抛错后 environ 中缓存键: ['bottle.request.body']   # B 已物化；但没有 bottle.request.json
J #2 -> 再次抛出 HTTPError 400                      # DictProperty 未写入，getter 重新执行
R    -> b'{"name": "oops", broken' (23 字节完整)      # SPOOL 可 rewind，raw 不受影响
F    -> [('{"name": "oops", broken', '')]
```

含义：视图缓存只在**成功返回**时建立；失败的 JSON 解析不会把 400 结果固化，也不会破坏共享 SPOOL（读取发生在 seek0 之后，异常后游标虽在 EOF，但下一个入口仍 rewind）。

### 6.4 实验 D：缓存同一性与大 body 阈值

- 同一请求上连续两次 `request.json`：`j1 is j2 → True`；连续两次 `request.forms`、`request.POST`：同一对象；命中缓存的重复访问不移动 SPOOL 游标（实测两次 J 后 `tell()==60`）。
- 同一 `environ` 上第二个 `BaseRequest(env)` 包装器共享全部缓存与 SPOOL（`r2.json is r1.json`、`r2.body is r1.body` 均为 `True`）；复制一份新 environ（新 `BytesIO`）则重新解析（值相等、对象不同）。
- 大 body：
  - 102410 字节 `application/x-www-form-urlencoded`：`request.body` 的 SPOOL 为 `_TemporaryFileWrapper`（有 `fileno`），raw 整读 102410 字节且可重复；`request.json` 因 ctype 闸门返回 `None`（**先于大小检查**）；`request.forms`/`POST` 抛 `HTTPError 413`；之后 raw 仍完整。
  - 102416 字节 `application/json`：`request.json` 抛 `HTTPError 413`（`content_length > MEMFILE_MAX` 检查在读取之前）；raw 经临时文件完整读出 102416 字节。

---

## 7. 状态时序总结（一次请求的完整生命周期）

1. WSGI 服务器/测试构造 `environ`，其中 `wsgi.input` 是原始一次性流，`CONTENT_LENGTH`/`CONTENT_TYPE` 等就绪；`BaseRequest(env)` 写入 `env['bottle.request']`。
2. 业务代码/插件/中间件按任意顺序访问视图：
   - 若第一个 body 相关入口是**非 JSON 类型下的 `request.json`**：仅写入 `env['bottle.request.json']=None`，Layer 0/1 均不变化。
   - 任何其他第一个 body 入口（`request.body`、JSON 类型的 `json`、任意类型的 `POST`/`forms`/`files`）触发 `_body`：Layer 0 被按分帧规则读到 EOF → 生成 Layer 1 SPOOL → 写入 `env['bottle.request.body']` 并把 `env['wsgi.input']` 指向同一 SPOOL（seek0）。**原始流在此刻被一次性消费完毕**，此后 Bottle 内部不再接触原始流对象。
3. 各解析视图按需从 SPOOL（每个读入口先 seek0）或其上游缓存（forms→POST、params→query+forms、files→POST）得到结果，并把结果缓存进 environ；成功一次，终身（本请求内）复用。
4. 用户代码若直接持有 SPOOL 句柄或 `environ['wsgi.input']`，其读取位置与 Bottle 视图的 rewind/整读相互干扰——这是顺序敏感性的唯一来源（§6.1）。
5. 请求结束，environ 与 SPOOL（可能是临时文件）随请求对象释放；Bottle 不会在 `POST`/解析后关闭 body 句柄（`test_body_noclose` 专门防回归）。

---

## 8. 实践建议

1. **在路由/插件内可以任意顺序混用 `request.body`、`request.forms`、`request.json`**：经属性入口访问时结果顺序无关、可重复读取，这是当前实现的稳定契约（有 `test_body`、`test_body_noclose`、`test_json_valid` 等测试覆盖）。
2. **不要长期持有 raw 句柄并假设其位置**：需要原始字节时优先在使用点写 `raw = request.body.read()`（每次都是“新属性访问 + rewind + 整读”）；若已 `f = request.body`，在自己读取前显式 `f.seek(0)`，且不要在调用过 `request.json`/`request.forms` 之后用同一个 `f` 期待从头读。
3. **需要在 Bottle 之前读取 body 的中间件，必须缓冲并回填可 seek 流**：例如读完后 `environ['wsgi.input'] = BytesIO(data)`（并保持/校正 `CONTENT_LENGTH`），再调用应用；否则所有 Bottle 视图只会看到游标之后的残余（§6.2）。审计/签名类中间件尤其容易踩中。
4. **按 Content-Type 选择视图，不要交叉期待**：JSON API 用 `request.json`（注意 400/413 会抛出，建议在错误处理中映射）；表单用 `request.forms`/`POST`/`files`。若一个端点要同时兼容 JSON 与表单，显式分支 `request.content_type`，或只取一次 `raw = request.body.read()` 后自行 `json.loads` / `urllib.parse.parse_qsl`，避免把 JSON 文本交给表单解析器得到幻影字段。
5. **测试构造请求时注意 environ 缓存共享**：同一 `environ` 重复包装 `BaseRequest` 会复用缓存与 SPOOL；隔离用例应使用新 environ（参考 `test/test_environ.py` 中 `wsgiref.util.setup_testing_defaults(e)` + 写流 + `seek(0)` 的标准写法）。

---

## 9. 复现实验脚本（精简版）

将以下内容保存为 `probe_views.py`，在仓库根目录运行 `python3 probe_views.py`（脚本从当前目录导入 `bottle.py`；若放在别处，把 `REPO` 改成仓库绝对路径并 `sys.path.insert`）。它复现 §4 的六顺序矩阵与 §6.1 的句柄游标实验：

```python
# -*- coding: utf-8 -*-
import itertools, sys
from io import BytesIO
from bottle import BaseRequest, HTTPError, json_dumps

BODY = json_dumps({"name": "bottle", "n": 42, "tags": ["a", "b"], "eq": "x=y"}).encode()

def make_env(ctype="application/json", pre_read=0):
    stream = BytesIO(BODY)
    if pre_read:
        stream.read(pre_read)
    return {"REQUEST_METHOD": "POST", "CONTENT_TYPE": ctype,
            "CONTENT_LENGTH": str(len(BODY)), "wsgi.input": stream,
            "wsgi.url_scheme": "http", "SERVER_NAME": "localhost",
            "SERVER_PORT": "80", "PATH_INFO": "/"}

def keys(env):
    return sorted(k.replace("bottle.request.", "")
                  for k in env if k.startswith("bottle.request."))

def act(req, ch):
    if ch == "R":
        return "R -> %r" % req.body.read()
    if ch == "F":
        return "F -> %r" % list(req.forms.allitems())
    if ch == "J":
        try:
            return "J -> %r" % req.json
        except HTTPError as e:
            return "J -> HTTPError %s" % e.status

for order in itertools.permutations("RFJ"):
    env, req = make_env(), None
    req = BaseRequest(env)
    print("ORDER", "->".join(order))
    for ch in order:
        print("  ", act(req, ch), "| cache:", keys(env))

# 句柄游标共享实验（§6.1）
env = make_env(); req = BaseRequest(env)
f = req.body
print("held f.read() #1:", len(f.read()), "bytes")
print("req.json:", req.json)
print("held f.read() #2 after json:", f.read())
print("fresh request.body.read():", len(req.body.read()), "bytes")
print("environ wsgi.input.read():", env["wsgi.input"].read())
```

完整实证还覆盖了：P47 无 `=` JSON、`application/json-rpc`、urlencoded/multipart 全排列、`PreReadMW` 端到端、非法 JSON 重试、缓存同一性、102400 阈值与临时文件类型；运行结果已整理进本文各表。既有测试复跑：`python3 -m pytest test/test_environ.py test/test_app.py test/test_wsgi.py -q`（本环境全部通过）。

---

## 10. 代码引用索引

- `bottle.py:168-191` — `DictProperty`：environ 键级惰性缓存，`None` 也缓存，异常不写入。
- `bottle.py:1119` — `BaseRequest.MEMFILE_MAX = 102400`。
- `bottle.py:1121-1126` — `BaseRequest.__init__`：`env['bottle.request'] = self`。
- `bottle.py:1190-1200` — `query`/`GET`：只解析 `QUERY_STRING`。
- `bottle.py:1202-1212` — `forms`：从 `POST` 过滤非 `FileUpload`。
- `bottle.py:1214-1223` — `params`：query + forms 合并。
- `bottle.py:1225-1235` — `files`：从 `POST` 筛选 `FileUpload`。
- `bottle.py:1237-1254` — `json`：Content-Type 闸门、`_get_body_string`、400。
- `bottle.py:1256-1262` — `_iter_body`：按 `Content-Length` 分帧读取。
- `bottle.py:1264-1290` — `_iter_chunked`：chunked 解码。
- `bottle.py:1292-1311` — `_body`：SPOOL 物化、超阈值转临时文件、**替换 `wsgi.input`**、seek0。
- `bottle.py:1313-1321` — `_get_body_string`：413 判定与 `read(maxread+1)`。
- `bottle.py:1323-1331` — 公共 `body` 属性：**每次访问 `seek(0)`**。
- `bottle.py:1342-1374` — `POST`：urlencoded 快路径 vs multipart 解析。
- `bottle.py:1432-1437` — `content_length`：缺失时 -1。
- `bottle.py:2941-2950` — `_parse_qsl`：`&` 切分 + 首个 `=` 切分 + percent 解码。
- `bottle.py:3154-3272` — `_MultipartParser` / `_lineiter`：共享流与 Content-Length 预算。
- `docs/tutorial.rst:665` — 官方文档对 `request.body` 缓冲语义与 `request['wsgi.input']` 直连流的说明。
- `test/test_environ.py:195-218` — `test_bodypost` / `test_body_noclose`；`246-284` — `test_body` / `test_bigbody` / `test_tobigbody`；`360-392` — `test_json_empty/noheader/tobig/valid`；`320-358` — `test_multipart`。

---

*AI 披露与许可：本报告由 Claude Code（Anthropic Claude Code CLI，运行模型 `auto_model/urm`）依据任务指令对本仓库源码进行追踪并运行实证探针撰写；过程中未修改 `bottle.py`、测试或其他仓库文件，探针脚本位于仓库外临时目录。依据仓库 `AGENTS.md` 的要求，本文档全部内容以**公共领域（Public Domain，CC0 1.0）**方式贡献。*
