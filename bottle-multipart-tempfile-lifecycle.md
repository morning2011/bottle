# Bottle multipart 上传临时文件生命周期排查

> 结论先行：**"请求结束"、"文件还能读"、"临时文件被清理"是三条独立的时间线，互不构成边界。**
> 读取指针的位置只决定下一次 `read()` 从哪里开始，与文件对象是否存活、磁盘条目是否存在毫无关系。
> Bottle 没有在请求结束时关闭任何请求侧临时文件的代码；清理完全依赖 CPython 的引用计数 + GC 终结器。

排查基于当前分支 `task/229` 的 `bottle.py`（实测环境 Python 3.12.3，Linux），验证脚本与原始输出见文末附录。

---

## 1. 两层独立的临时文件

一次超过 `MEMFILE_MAX`（默认 102400 字节，`bottle.py:1119`）的 multipart 上传会产生**两个互不相干**的 `NamedTemporaryFile`：

| 层 | 创建位置 | 触发条件 | 持有者 |
|---|---|---|---|
| L1 请求体整体假脱机 | `BaseRequest._body`，`bottle.py:1305` | 整个请求体累计字节 > `MEMFILE_MAX` | 替换 `environ['wsgi.input']`，同时缓存于 `environ['bottle.request.body']` |
| L2 单个 part 假脱机 | `_MultipartPart.write_body`，`bottle.py:3326-3327` | 单个 part 累计字节 > `memfile_limit`（POST 路径传入的也是 `MEMFILE_MAX`，`bottle.py:1363-1365`） | `_MultipartPart.file` → 交给 `FileUpload.file`（`bottle.py:1371-1372`） |

关键事实：L2 的 part 文件是解析器**新建**的，数据从 L1 的 body 流中再拷贝一份，二者不是同一个对象（实测 `upload.file is request.body` 为 `False`）。小 part 不触发 L2，只存在 `BytesIO` 内存缓冲（`bottle.py:3338`），没有 fd、没有磁盘条目，GC 时直接回收内存。

## 2. 读取指针的实际语义

指针是文件对象上的一个整数偏移量，**只影响下一次读写的位置**，不参与任何生命周期判定。实测确认的规则：

1. **part 解析完成时指针在 0。** `_MultipartPart.finish()` 在 part 边界处调用 `self.file.seek(0)`（`bottle.py:3358-3361`），因此路由函数第一次拿到 `request.files['x'].file` 时 `tell() == 0`，无需手动 `seek(0)` 即可读（对应测试 `test/test_multipart.py::test_file_seek`）。
2. **读取后指针单调前进，不会自动回绕。** 读到 EOF 后再次 `read()` 返回 `b''`，但数据一字节都没丢——此时文件仍然存在、fd 仍然打开，手动 `seek(0)` 后可完整重读。**"读不出数据"和"文件已清理"是两回事。**
3. **`FileUpload.save()` 不会先 `seek(0)`。** `_copy_file` 从**当前指针**开始拷贝，并在结束时把指针恢复到进入前的偏移（`bottle.py:2665-2671`）。若处理函数此前已把文件读到 EOF 又没有 `seek(0)`，`save()` 会静默拷贝 0 字节，而源临时文件里的全部数据依然完好。这是"指针位置 ≠ 文件存在时间"最容易引发实际 bug 的点。
4. **`FileUpload.raw` / `.value` 读完会恢复原指针**（`bottle.py:3373-3382`）。
5. **`request.body` 属性每次访问都 `seek(0)`**（`bottle.py:1330`），但这只作用于 L1 body 对象；对 L2 part 文件的指针没有任何影响（实测：part `read(123)` 后访问 `request.body`，part 指针仍为 123）。
6. **`request.POST` / `.files` / `.forms` 是 `DictProperty` 缓存**（`bottle.py:168-191`），首次解析后整个 `FormsDict`（含 `FileUpload`）存入 environ，重复访问不会重新解析、不会重置指针，返回的是同一个 `FileUpload` 对象。

## 3. "请求结束"为什么不等于"文件被清理"

### 3.1 WSGI 入口没有任何请求侧清理动作

`Bottle.wsgi`（`bottle.py:1053-1083`）和 `_handle`（`bottle.py:939-978`）中的 `close()` / `_try_close()` 全部作用于**响应输出对象**（`out`），没有一行代码关闭 `request.body` 或 `FileUpload.file`。`BaseRequest` 也没有 `close()` 方法（`bottle.py:1653` 的 `close()` 属于 `BaseResponse`）；`FileUpload` 同样没有 `close()`，对外只暴露 `save()`。

### 3.2 唯一的显式关闭路径：解析器内部

`_MultipartPart.close()`（`bottle.py:3384-3387`）只在两种情况下被调用：

- 解析中途抛 `MultipartError` 时，关闭**当前在途** part（`bottle.py:3268-3270`）；
- 流意外结束、生成器的 `for` 循环走 `else` 分支时（`bottle.py:3271-3272`）。

实测：构造被截断的 multipart 流触发 `MultipartError` 后，失败解析新建的临时 fd 全部被释放，无残留。但正常解析完成的 part 不会走这里——它们的文件句柄原封不动地交给了 `FileUpload`。

### 3.3 真正的清理边界：引用计数 / GC 终结器

`NamedTemporaryFile(delete=True)` 的删除挂在文件对象的 close/终结上。因此生命周期边界是**最后一个强引用消失的时刻**，而不是 HTTP 响应发出的时刻。引用链为：

```
threading.local (LocalRequest.environ, bottle.py:1856-1881)
  └─ environ dict
      ├─ ['wsgi.input'] / ['bottle.request.body']  → L1 NamedTemporaryFile
      └─ ['bottle.request.post'] (FormsDict)
           └─ [字段名] → FileUpload.file            → L2 NamedTemporaryFile
```

实测的三种边界：

1. **直接使用 `BaseRequest(environ)`（或单元测试式用法）**：environ dict 被释放后，下一次 GC 周期内两层临时文件对象均被终结，fd 关闭、磁盘路径删除。
2. **真实服务器（以 wsgiref 为例）**：`LocalRequest` 把 environ 存进工作线程的 `threading.local()`。响应已完整发回客户端之后，该线程的 TLS 槽位**仍持有上一请求的 environ**，所以临时文件在两次请求之间继续存活、fd 继续打开。直到同一线程处理下一个请求、`request.bind(new_environ)`（`bottle.py:944`）覆写 TLS 槽位，旧 environ 才失去引用，旧文件在下一次 GC 时被关闭删除——即**清理时点滞后一个请求**，稳态下每线程只保留最近一个请求的临时文件，不会无限累积（实测连续 3 个请求，fd 号被新文件复用，旧 inode 全部消失）。线程死亡时，最后一个请求的 environ 随之释放。
3. **处理函数自己"逃逸"了对象**：若把 `FileUpload`（或其 `.file`）存进模块级容器、缓存、后台任务、闭包长生命周期对象等，TLS 槽位被覆写也救不了——强引用不断，fd 与磁盘文件就一直存活。这是应用层唯一能造成真正长期泄漏的方式。

### 3.4 磁盘条目的可见性随 stdlib 版本变化

- 本次实测的 Python 3.12：临时文件在打开期间路径**仍然可见**，在 close/终结时删除；
- 旧版 CPython（POSIX）：`NamedTemporaryFile` 创建后立即 `unlink`，目录项当场消失，数据只靠打开的 fd 存活，close 后无法再通过路径访问。

两种实现下，生命周期的实际边界都是**文件对象 close/终结**，排查时不要用"路径是否存在"判断文件是否还活着，应看 `/proc/self/fd` 与对象引用。

## 4. 三条时间线的对照

```
 HTTP 请求处理
 ├─ 解析 multipart
 │   ├─ part 超 memfile_limit → 建 L2 临时文件，边解析边写
 │   └─ part 边界 → finish() → seek(0)，FileUpload 接管，指针=0
 ├─ 路由函数执行
 │   ├─ read() 推进指针（文件存活不受影响，EOF 处 read() 得 b'' 但数据仍在）
 │   ├─ save() 从当前指针拷贝，结束恢复指针（不 seek(0)，EOF 处调用拷贝 0 字节）
 │   └─ 若把 FileUpload 存到全局 → 生命周期被应用拉长
 ├─ 响应返回客户端  ← 注意：此处没有任何请求侧 close()
 │   真实服务器下 TLS 仍持有 environ，两层临时文件继续存活
 ├─ 同线程下一请求 bind() → 旧 environ 出 TLS → GC → close/删除（滞后一个请求）
 └─ （或线程死亡 / 应用释放自持引用 → GC → close/删除）
```

## 5. 实践建议

1. **读取上传文件前显式 `upload.file.seek(0)`**，不要假设指针位置；尤其是先做过校验性读取、再调用 `upload.save()` 的场景。
2. **不要把 `FileUpload` / `upload.file` 存入长生命周期容器**；确需异步处理时，先 `save()` 到应用自己管理的路径，让临时文件随请求释放。
3. 需要确定性释放时可直接 `upload.file.close()`（`FileUpload` 本身无 `close()`）；关闭后该 part 不可再读，但不影响同一请求的其他 part 和 body。
4. 容量规划要按"每工作线程 + 1 个请求"的假脱机占用估算，而不是按"请求结束即释放"估算；`MEMFILE_MAX` 同时控制 L1 整体假脱机阈值和 L2 单 part 阈值。
5. 排查泄漏时区分三件事：对象是否存活（weakref）、fd 是否打开（`/proc/self/fd`）、路径是否存在（取决于 stdlib 版本），三者不能互相替代。

## 附录：验证方法

- 静态依据：`bottle.py:1292-1311`（L1 假脱机）、`bottle.py:1342-1374`（POST 解析与缓存）、`bottle.py:2628-2690`（FileUpload/save 指针语义）、`bottle.py:3218-3387`（multipart 解析器、part 切换磁盘、finish/close 路径）、`bottle.py:939-1087`（请求处理与 WSGI 入口无请求侧清理）、`bottle.py:1856-1881`（线程局部 environ）。
- 实测脚本（`python3 -I` 运行，位于项目外的临时目录）覆盖：指针前进/回绕、EOF 后 `save()` 拷贝 0 字节、解析报错路径 fd 释放、函数作用域与 TLS 两种 GC 边界、wsgiref 连续请求的"滞后一个请求"清理、fd 号复用与 inode 区分、两层临时文件的删除时点。
- 回归：`python3 -I -m pytest test/test_multipart.py test/test_fileupload.py test/test_environ.py -q` → 106 passed。
