# Bottle 生成器响应：提交时机与异常传播分析

> 主题：流式（generator / iterable）响应在**首字节提交之前**与**之后**，异常分别如何传播、最终响应能否被改写。
>
> 分析对象：工作区 `/srv/fb2/morning2011/0217-bottle-4-606c3913` 中的 `bottle.py`（`__version__ = '0.14-dev'`，HEAD `4bf4816`）。
> 验证环境：Python 3.12.3，参考 WSGI 服务器为标准库 `wsgiref`；仓库测试 `python3 -m unittest test.test_wsgi test.test_exc` → **48 tests OK**。
> 验证日期：2026-12-06。

---

## 1. 一句话结论

Bottle 对生成器响应做了一次**提前的"首块窥视"（peek）**：`Bottle._cast()` 会在调用 `start_response` **之前**先 `next(generator)` 取出第一个非空产出。因此：

- **首字节之前（生成器执行到第一个 `yield` 之前的代码段）抛出的异常**，仍处在 Bottle 的异常兜底范围内：默认 `catchall=True` 时会被转换成一个完整的 `500` 错误页（或生成器主动给出的 `HTTPResponse`/`HTTPError`），**状态行、响应头、响应体全部可以被异常路径替换**，客户端最终收到的是错误响应而不是生成器原本准备的 `200` 流。
- **首字节之后（第一个块已被取出并交给服务器、生成器在后续 `next()` 中才抛出的异常）**，Bottle 的 `wsgi()` 调用栈已经返回，其 `try/except` 不再覆盖迭代过程；异常直接传播到 WSGI 服务器的迭代循环。此时 `start_response` 早已用 `200`（或首块前设定的状态）定型，**Bottle 无法再改成错误页**；参考服务器 `wsgiref` 只记录 traceback、关闭迭代器并断开连接，客户端得到的是"状态码 200 + 已发出的前缀体 + 截断"。

换言之，题目所述的分界点在 Bottle 实现里精确对应于 **`bottle.py:1022` 的首次 `next(iout)` 成功与否**，而线缆意义上的首字节提交发生在更后面的服务器首次 `write()`（`wsgiref/handlers.py:290-298`）。

---

## 2. 两个必须区分的"提交"边界

"响应提交"在 WSGI 技术栈里其实有两层，混为一谈会误判异常的后果：

| 边界 | 动作 | 代码位置 | 提交后谁还能改响应 |
|---|---|---|---|
| **Bottle 层提交（WSGI 契约层）** | Bottle 调用服务器提供的 `start_response(status_line, headerlist, exc_info)`，把最终状态行与头列表交给服务器 | `bottle.py:1066`（`Bottle.wsgi`） | Bottle 自身不再改；服务器在**尚未发出字节**时理论上仍可借助 `exc_info`/二次 `start_response` 处理错误（`wsgiref` 仅做 `headers_sent` 检查，见 `handlers.py:228-235`） |
| **线缆层提交（首字节）** | 服务器把状态行+响应头+第一个 body 块真正写入 socket 并 flush | `wsgiref/handlers.py:290-299`（首次 `write()` 内调用 `send_headers()`，`346-353`） | 任何人都不能再改状态码/头；只能继续写体或中断流 |

Bottle 的 peek 设计让这两个边界之间**没有用户代码执行窗口**：首块在 `_cast` 中已被取出并缓存进 `itertools.chain([first], iout)`（`bottle.py:1041`），`wsgi()` 随即 `start_response` 并返回包装迭代器；服务器第一次迭代时从 `chain` 拿到的是**已缓存的 `first`**，不会恢复生成器。于是实际时序是：

```
生成器 prologue（到首个非空 yield）  →  Bottle start_response  →  服务器 write(首块) = 线缆首字节
        ↑ 异常可被 Bottle 改写响应                  ↑ Bottle 定型        ↑ 此后异常只能截断流
```

文档 `docs/tutorial.rst:320-322` 对用户承诺的契约是：

> "HTTP status code and headers are sent to the browser as soon as the iterable yields its first non-empty value. Changing these later has no effect. If the first element of the iterable is either `HTTPError` or `HTTPResponse`, the rest of the iterator is ignored."

本报告的代码与实验表明，这句话在实现上由"`_cast` 提前取首个非空块 + 服务器首块 write 时发头"两段共同保证。

---

## 3. 完整调用链与关键代码定位

### 3.1 入口：`Bottle.__call__` → `Bottle.wsgi`

`bottle.py:1085-1087`：

```python
def __call__(self, environ, start_response):
    """ Each instance of :class:'Bottle' is a WSGI application. """
    return self.wsgi(environ, start_response)
```

`Bottle.wsgi`（`bottle.py:1053-1083`）的结构是分析的核心：

```python
def wsgi(self, environ, start_response):
    out = None
    try:
        out = self._cast(self._handle(environ))          # 1057：处理请求 + 窥视首块
        # rfc2616 section 4.3
        if response._status[0] in (100, 101, 204, 304) \
           or environ['REQUEST_METHOD'] == 'HEAD':      # 1059-1060
            if hasattr(out, 'close'): out.close()
            out = []                                     # 1062：HEAD/特殊状态丢弃体
        exc_info = environ.get('bottle.exc_info')        # 1063
        if exc_info is not None:
            del environ['bottle.exc_info']
        start_response(response.status_line, response.headerlist, exc_info)  # 1066 ★Bottle 提交★
        return out                                        # 1067：返回迭代器，try 块结束
    except (KeyboardInterrupt, SystemExit, MemoryError):
        raise                                            # 1068-1069：不兜底
    except Exception as E:
        _try_close(out)                                  # 1071
        if not self.catchall: raise                      # 1072：配置关闭则穿透
        err = '<h1>Critical error ...</h1>' ...          # 1073-1078：DEBUG 时含 traceback
        environ['wsgi.errors'].write(err) ...            # 1079-1080
        headers = [('Content-Type', 'text/html; charset=UTF-8')]
        start_response('500 INTERNAL SERVER ERROR', headers, sys.exc_info())  # 1082
        return [tob(err)]                                # 1083
```

关键点：`try` 块覆盖的是**同步的"处理 + 转型 + 调用 `start_response`"阶段**。`return out` 之后，服务器才开始迭代 `out`；迭代期间的异常发生在 `wsgi()` 栈帧之外，`1070` 的 `except` 永远看不到它们。

### 3.2 请求处理：`Bottle._handle`

`bottle.py:939-978`：

1. `response.bind()`（`945`）把线程局部的全局 `response` 重置为 `BaseResponse` 默认状态：`_status = (200, 'OK')`、`_headers = {}`、默认 `Content-Type: text/html; charset=UTF-8`（`bottle.py:1598-1599`、`1610-1624`、`1740-1741`）。
2. 执行 `before_request` 钩子（`950`）、路由匹配（`951`）。
3. `out = route.call(**args)`（`955`）。`Route.call` 是缓存属性，返回经插件包装的回调（`bottle.py:496-500`、`522-525`）。Bottle 默认安装 `JSONPlugin` 与 `TemplatePlugin`（`bottle.py:626-627`）；对生成器返回值，`JSONPlugin.wrapper` 中 `isinstance(rv, dict)` 与 `isinstance(rv, HTTPResponse ...)` 均为假，**原样返回生成器**（`bottle.py:1962-1978`）。
4. **生成器视图被调用时，函数体一行都不会执行**——得到的只是一个 generator 对象。
5. `finally`（`958-965`）：若 `out` 是 `HTTPResponse` 则 `out.apply(response)` 复制其状态/头/体；随后触发 `after_request` 钩子。注意：**`after_request` 钩子此刻运行，早于生成器函数体的任何一行**（实证见 §6.3）。钩子若抛出 `HTTPResponse`，会作为新的 `out` 并 `apply`；若抛出普通异常，则落入外层 `except Exception`（`968-976`）：写 `wsgi.errors`、保存 `environ['bottle.exc_info'] = sys.exc_info()`、构造 `HTTPError(500, ...)` 并 `apply(response)`。
6. 返回 `out`（对生成器路由而言就是 generator）。

> 因此 `_handle` 的异常兜底只覆盖"路由调用本身"和钩子；对生成器函数，真正的函数体执行被推迟到了 `_cast` 的 peek。

### 3.3 转型与窥视：`Bottle._cast`（分界所在）

`bottle.py:980-1051`。与生成器相关的核心片段：

```python
# Handle Iterables. We peek into them to detect their inner type.
try:
    iout = iter(out)
    first = next(iout)          # 1022 ★首次驱动生成器：执行到第一个 yield
    while not first:             # 1023：跳过空产出（b'' / '' 等假值）
        first = next(iout)       # 1024
except StopIteration:            # 1025：生成器一个非空块都没有
    _try_close(out)
    return self._cast('')
except HTTPResponse as E:        # 1028：生成器内 raise HTTPResponse/HTTPError
    first = E
except (KeyboardInterrupt, SystemExit, MemoryError):
    raise                        # 1030-1031
except Exception as error:       # 1032：★首块之前的任何异常★
    _try_close(out)              # 1033：关闭生成器（触发其 finally）
    if not self.catchall: raise  # 1034：catchall=False → 穿透到 wsgi/服务器
    first = HTTPError(500, 'Unhandled exception', error, format_exc())  # 1035

if isinstance(first, HTTPResponse):      # 1038：首块是/抛出 HTTPResponse 或 HTTPError
    return self._cast(first)            # 1039：按其状态与错误处理器重新渲染
elif isinstance(first, bytes):           # 1040
    new_iter = itertools.chain([first], iout)          # 1041：缓存首块
elif isinstance(first, str):             # 1042
    encoder = lambda x: x.encode(response.charset)
    new_iter = map(encoder, itertools.chain([first], iout))  # 1043-1044
else:                                    # 1045：首块类型不支持
    _try_close(out)
    return self._cast(HTTPError(500, 'Unsupported response type: %s' % type(first)))

if hasattr(out, 'close'):                # 1049：generator 有 close
    new_iter = _closeiter(new_iter, out.close)  # 1050：给无属性的 chain/map 挂 close
return new_iter                          # 1051
```

两条递归路径决定了"异常/特殊首元素如何改写响应"：

- `HTTPError` 分支（`1003-1007`）：`out.apply(response)` 覆盖全局响应状态与头，再调用 `self.error_handler.get(status_code, self.default_error_handler)(out)` 渲染错误页，递归 `_cast` 渲染结果（最终是带 `Content-Length` 的 bytes 列表）。
- `HTTPResponse` 分支（`1008-1010`）：`out.apply(response)` 后递归 `_cast(out.body)`。`HTTPResponse.apply` 直接整体复制 `_status/_headers/_cookies/body`（`bottle.py:1912-1917`）——**生成器 prologue 此前对全局 `response` 做的状态/头修改会被整体覆盖**（实证见 §6.1 `/before`：生成器设置的 `202` 与 `X-Prepared` 在 500 响应中消失）。

`_closeiter`（`bottle.py:2517-2530`）只是给 `itertools.chain`/`map` 这类不能挂属性的迭代器补一个 `.close()`，调用时执行原始生成器的 `close` 回调；`_try_close`（`2533-2539`）吞掉 close 中的异常。

### 3.4 服务器侧迭代与提交（以 wsgiref 为参考实现）

Bottle 返回的 `_closeiter` 被 WSGI 服务器迭代。`wsgiref/handlers.py`：

- `BaseHandler.start_response`（`225-249`）：**只保存** `status` 与头到 `self.status/self.headers`，返回 `self.write`；不写 socket。若带 `exc_info` 且 `headers_sent` 已为真则 `raise`（`228-233`）。
- `BaseHandler.write`（`281-299`）：第一次写数据时 `not self.headers_sent` → `self.send_headers()`（`290-293`）；`send_headers`（`346-353`）设置 `headers_sent=True` 并写出状态行（`HTTP/%s %s`，`http_version` 类属性为 `"1.0"`，`handlers.py:104,267-279`）与头，随后 `write` 写出 body 并 `_flush()`。**这就是线缆首字节提交点。**
- `BaseHandler.finish_response`（`173-196`）：

  ```python
  try:
      if not self.result_is_file() or not self.sendfile():
          for data in self.result:   # 183：迭代 Bottle 返回值
              self.write(data)
          self.finish_content()
  except:
      if hasattr(self.result, 'close'):
          self.result.close()         # 189-190：→ _closeiter.close() → 生成器 close
      raise                           # 191：异常继续上抛
  else:
      self.close()                    # 196：正常完成才 close（ServerHandler 还会写访问日志）
  ```

- `BaseHandler.run`（`128-149`）捕获迭代异常并调用 `handle_error`（`382-388`）：先 `log_exception` 把完整 traceback 打到 `wsgi.errors`/stderr；**仅当 `not self.headers_sent` 时**才用 `error_output`（`390-404`，默认通用 500 纯文本）生成错误响应并 `finish_response`；若头已发出，什么都不补发（源码注释：`# XXX else: attempt advanced recovery techniques for HTML or text?`）。
- `wsgiref/simple_server.py:32-38` 的 `ServerHandler.close` 还会调用 `request_handler.log_request(...)` 输出访问日志；该 `close()` 在"首字节后迭代异常"路径上不会被 `finish_response` 的成功分支调用，因此截断请求连访问日志行都不会产生（但 traceback 会记录）——实验 stderr 中可观察到这一点。

---

## 4. 首字节前后的响应状态（明确报告）

### 4.1 状态总表

| # | 阶段（时间顺序） | 执行代码 | 状态行 | 响应头 | 响应体 | 异常发生时的传播与最终响应 |
|---|---|---|---|---|---|---|
| S0 | 路由回调是生成器函数，`route.call(**args)` 被调用 | `bottle.py:955` → `Route.call` | 全局 `response` 刚被 `bind()` 重置：`200 OK` | 默认 `Content-Type: text/html; charset=UTF-8`（`headerlist` 尚未被求值） | 无 | 调用本身不执行生成器体；同步阶段异常由 `_handle` 兜底为 500（设置 `bottle.exc_info`） |
| S1 | `before_request` → `after_request` 钩子执行 | `bottle.py:950,962` | 钩子可改 `response.status` | 钩子可增删头（实证 `X-After-Hook` 生效） | — | 钩子抛普通异常 → `_handle` 外层 `except` → 500 错误页；抛 `HTTPResponse` → 采用该响应 |
| **S2** | **`_cast` 首次 `next()` 窥视：生成器执行到第一个非空 `yield` 之前** | `bottle.py:1021-1024` | 生成器 prologue 可改状态（如实验设 `202`） | prologue 可设头（如 `X-Prepared`） | 尚未产出 | **首字节前窗口**：见 §4.2。异常可完全改写最终响应 |
| S3 | `Bottle.wsgi` 调用 `start_response(status_line, headerlist, ...)` | `bottle.py:1066` | 此刻求值并定型（默认 200 或 S1/S2 设定值；错误路径为 500/4xx） | `response.headerlist` 快照为 WSGI 头列表传入服务器；生成器路径**不设 `Content-Length`** | 首块已缓存于 `chain` | 此调用自身若抛异常（如服务器 `start_response` 故障），落入 `wsgi` 的 `except`（`1070-1083`）尝试二次 500 |
| S4 | 服务器收到返回迭代器，第一次 `next()` 取缓存首块并 `write()` | `wsgiref/handlers.py:183-184,290-298` | wsgiref 此刻才把状态行写入 socket（其状态行版本号固定显示 `HTTP/1.0`） | 头此刻真正上线 | 首块随头一起 flush | 此步无用户代码；socket 写错误（断连）由 wsgiref 按连接错误处理 |
| **S5** | **线缆首字节已提交；服务器迭代第 2 个及以后的块，生成器从 `yield` 后恢复** | `bottle.py:1041-1050` 的包装器 → 生成器；服务器循环 `handlers.py:183` | **已上线，不可更改**（保持 S3 的值，通常 `200 OK`） | **已上线，不可更改** | 已发送的前缀块留在客户端；后续块按需产出 | **首字节后窗口**：见 §4.3。Bottle 不捕获，异常直达服务器，响应只能截断 |

### 4.2 首字节之前（S2，peek 窗口）——异常仍能改变最终响应

这是题目前半句的精确落点。`_cast` 的 `try/except`（`bottle.py:1020-1035`）把首次驱动生成器期间的异常全部纳入 Bottle 的错误体系：

1. **生成器在第一个非空 `yield` 之前抛出普通异常**（默认 `catchall=True`）：
   - 异常在 `bottle.py:1032` 被捕获，先 `_try_close(out)` 关闭生成器（其 `finally`/`GeneratorExit` 清理在此刻执行）；
   - 构造 `HTTPError(500, 'Unhandled exception', error, format_exc())`（`1035`）；
   - 递归 `_cast(first)` 进入 `HTTPError` 分支（`1003-1007`）：`out.apply(response)` **用 500 错误对象整体覆盖**生成器/prologue/钩子留下的状态与头，再经 `app.error_handler[500]`（默认 `default_error_handler` 渲染 `ERROR_PAGE_TEMPLATE`，`bottle.py:936-937,4484-4522`）生成 HTML；
   - 回到 `wsgi`，`start_response('500 Internal Server Error', [('Content-Length', '746'), ('Content-Type', 'text/html; charset=UTF-8')])`（实测长度随模板/URL 变化），返回完整错误页列表。
   - **客户端最终收到完整的 500 错误页**——与"生成器原本想返回的 200 流"完全不同。实证 §6.1 `/before`、§6.2 裸 socket 报文。
   - 两个附带事实：
     - 此路径**不写** `environ['wsgi.errors']`（与 `_handle` 的同步异常路径 `972-973` 不同）；原始 traceback 只挂在 `HTTPError.traceback/exception` 上。默认 `DEBUG=False`（`bottle.py:4471`）时错误页只显示 `<pre>Unhandled exception</pre>`，不回显异常细节；`bottle.debug(True)` 后错误页会包含 `Exception:` 与完整 `Traceback:` 两段（实证 §6.3，生产环境开启有信息泄露风险）。需要服务端留痕时，应注册自定义 `@app.error(500)` 处理器记录 `err.exception`/`err.traceback`。
2. **生成器抛出 `HTTPResponse`/`HTTPError`**（`1028-1029`）：被 `except HTTPResponse as E: first = E` 接住，走 `1038-1039` 递归——`HTTPError(403, ...)` 触发 403 错误页（实测状态 `403 Forbidden`、页体含生成器给出的消息）；普通 `HTTPResponse(418, ..., headers={'X-Tea': ...})` 则原样采用其状态与头（实测 `418 I'm a teapot` + `X-Tea: EarlGrey` + 体 `teapot-body`）。
3. **生成器把 `HTTPResponse`/`HTTPError` 作为首个产出 `yield`**：同样在 `1038` 被识别并递归处理，文档所述"first element is HTTPError/HTTPResponse, the rest of the iterator is ignored"即此分支；原生成器被挂起后不再被驱动（未显式 `close`，依赖引用释放/GC 回收，CPython 下立即触发其清理）。
4. **空产出不算提交**：`yield b''`、`yield ''` 等假值会被 `while not first`（`1023-1024`）跳过并继续 `next()`。实测 `/empty-then-boom` 连续 `yield b''` 两次后抛出的异常仍在 peek 窗口内，得到完整 500 页。**实践含义：若希望尽早提交响应头（例如 SSE），第一个 `yield` 必须是非空块**（如 `yield b': connected\n\n'`）；只 `yield b''` 不会让 `start_response` 提前。
5. **`catchall=False`**（`app.config['catchall'] = False`）：`bottle.py:1034` 的 `raise` 把原始异常重新抛出，经 `wsgi` 的 `except Exception`（`1070-1072`）再次 `if not self.catchall: raise` 穿透——此时 Bottle 的 `start_response` **一次都没有被调用**（实测记录器 `called=0`）。异常由 WSGI 服务器接管：`wsgiref` 的 `handle_error` 因 `headers_sent=False` 发送自己的通用 `500` 纯文本页（`Content-Type: text/plain`，`Content-Length: 59`，"A server error occurred. Please contact the administrator."），并在 stderr 记录含 Bottle 完整帧的 traceback（实证 §6.2 `before_nocatchall`）。
6. `KeyboardInterrupt`/`SystemExit`/`MemoryError` 在 `_cast`（`1030-1031`）与 `wsgi`（`1068-1069`）都被刻意重新抛出，不走错误页。

### 4.3 首字节之后（S5，迭代窗口）——处理方式完全不同

当第一个非空块成功 peek，`_cast` 返回 `_closeiter(chain/map, out.close)`；`wsgi` 调用 `start_response(200/..., headerlist)` 并 `return out`。此后：

1. Bottle 栈帧已退出，**没有任何 `try/except` 包裹服务器对返回迭代器的后续 `next()`**。生成器在第二个及以后的 `yield` 之后抛出的异常（或 `str` 编码 `map` 中的 `UnicodeEncodeError` 等包装器异常）会穿过 `chain`/`map`/`_closeiter`，直接到达服务器的迭代循环。实测 `/after`（`yield b'PART1-'` 后 `raise RuntimeError`）的事件序列为：

   ```
   start_response('200 OK', [('Content-Type', 'text/html; charset=UTF-8')])
   iter-next #0 -> b'PART1-'        # 缓存首块，不执行生成器
   iter-next #1 -> RuntimeError: BOOM after first yield   # 生成器恢复后抛出
   ```

   且无论 `catchall` 是 `True` 还是 `False`，该路径行为完全一致（`catchall` 只影响 Bottle 同步/peek 阶段的兜底）。
2. 在参考服务器 `wsgiref` 下的结局（裸 socket 实测 `/after` 的 141 字节原始报文）：

   ```http
   HTTP/1.0 200 OK
   Date: Sun, 06 Dec 2026 16:10:32 GMT
   Server: WSGIServer/0.2 CPython/3.12.3
   Content-Type: text/html; charset=UTF-8

   PART1-
   ```

   随后连接关闭（测试请求带 `Connection: close`），客户端读到 EOF——**状态码保持 `200`，没有 `Content-Length`（生成器路径 Bottle 不设置；wsgiref 的 `set_content_length` 对 `_closeiter` 取 `len()` 失败后也不补），也没有 chunked 编码**（wsgiref 不实现自动分块，靠连接关闭定界），body 在 `PART1-` 处截断。
3. 服务器侧动作与日志（实测捕获的 stderr）：

   ```text
   Traceback (most recent call last):
     File "/usr/lib/python3.12/wsgiref/handlers.py", line 183, in finish_response
       for data in self.result:
     File "<stdin>", line 18, in after
   RuntimeError: WIRE-BOOM after first yield
   ```

   即 `finish_response` 的 `except` 调用 `self.result.close()`（→ `_closeiter.close()` → 生成器 `close()`，使生成器内 `try/finally` 清理执行）后重新抛出；`run` 的 `handle_error` 记录 traceback；因 `headers_sent=True`，**不发送任何错误页**；`ServerHandler.close()`/访问日志路径也被跳过。
4. 生产 WSGI 服务器（gunicorn、uWSGI、waitress、meinheld、Cheroot 等，Bottle 在 `bottle.py:3398-3670` 提供了对应适配器）同样在迭代器外层捕获异常、记录日志并终止响应；差异只在线缆表现：启用 chunked 的服务器可能发出异常/终止分块，带 `Content-Length` 时客户端判定正文不完整，或直接重置/关闭连接。**没有任何服务器能在头已发出后把 200 改成 500。**

---

## 5. 异常传播路径图

```text
HTTP 请求
│
└─ Bottle.__call__                         bottle.py:1085
   └─ Bottle.wsgi                          bottle.py:1053
      │
      ├─ out = _cast(_handle(environ))     bottle.py:1057   ← wsgi 的 try 开始
      │   │
      │   ├─ _handle                       bottle.py:939
      │   │   ├─ response.bind()           重置为 200 / 默认 Content-Type
      │   │   ├─ before_request hooks      bottle.py:950
      │   │   ├─ router.match
      │   │   ├─ route.call(**args)        bottle.py:955
      │   │   │    └─ 生成器视图() → 只创建 generator，函数体未执行
      │   │   ├─ finally: after_request hooks  bottle.py:962  ★早于生成器体★
      │   │   └─ except Exception → HTTPError(500) + wsgi.errors + bottle.exc_info
      │
      │   └─ _cast                         bottle.py:980
      │       └─ first = next(iout)  ★PEEK★  bottle.py:1022
      │           ├─ 首个非空 yield 正常 → chain([first], iout) / map(encode,…)
      │           │                          + _closeiter(..., out.close)  1041-1050
      │           ├─ 抛普通异常 + catchall=True
      │           │     → HTTPError(500,'Unhandled exception',…)  1035
      │           │     → error_handler 渲染 → 完整 500 页（apply 覆盖 response）
      │           ├─ 抛/产出 HTTPResponse|HTTPError → 采用其状态/头/错误页 1003-1009,1028,1038
      │           └─ 抛异常 + catchall=False → raise 穿透（start_response 尚未调用）
      │
      ├─ start_response(response.status_line, response.headerlist, …)  bottle.py:1066 ★Bottle 提交★
      └─ return out                        bottle.py:1067   ← wsgi 的 try 结束
                                                   │
                                                   ▼
                              WSGI 服务器迭代（wsgiref 示例）
                              handler.run → finish_response
                                for data in result: write(data)
                                  第 1 块 = 缓存的 first
                                    → write → send_headers()  ★线缆首字节提交★
                                                      （状态行+头+首块 flush）
                                  第 2+ 块 → next(generator)
                                    ├─ 正常 → 继续写体
                                    └─ 抛异常：
                                        finish_response except → result.close()
                                          → _closeiter.close() → generator.close()（finally 清理）
                                        → raise → run → handle_error
                                          → log_exception(traceback → wsgi.errors/stderr)
                                          → headers_sent=True：不发错误页
                                        → 连接终止；客户端收到截断的 200 流
```

---

## 6. 实证验证记录

以下实验均在本工作区用仓库自带 `bottle.py` 运行（`python3 -I`，脚本内显式 `sys.path.insert` 到工作区），未修改任何仓库文件。

### 6.1 进程内记录型 WSGI 驱动（观测 `start_response` 调用次数/状态与迭代事件顺序）

对一个全新 `bottle.Bottle()`（含默认 JSON/Template 插件）注册 6 条生成器路由，用记录 `start_response` 参数并逐块迭代的驱动运行。`catchall=True` 结果：

| 路由 | 生成器行为 | `start_response` | 迭代结果 | 最终响应 |
|---|---|---|---|---|
| `/before` | 首条语句即 `raise RuntimeError`（此前把 `response` 设为 `202` + `X-Prepared`） | 1 次，**`500 Internal Server Error`**，头仅 `Content-Length: 746`、`Content-Type: text/html; charset=UTF-8` | 返回 `list`，单次取出完整错误页 | 完整 500 HTML，`<pre>Unhandled exception</pre>`；预设的 202/`X-Prepared` 被覆盖 |
| `/empty-then-boom` | 两个 `yield b''` 后 `raise ValueError` | 1 次，**500**（CL 755） | 完整错误页 | 空块被 peek 循环跳过，异常仍在窗口内 |
| `/raise-httperror` | `raise HTTPError(403, 'forbidden-by-generator')` | 1 次，**`403 Forbidden`**（CL 734） | 默认 403 错误页，含给定消息 | 错误处理器接管 |
| `/yield-httpresponse` | `yield HTTPResponse('teapot-body', 418, headers={'X-Tea':'EarlGrey'})` | 1 次，**`418 I'm a teapot`**，含 `X-Tea: EarlGrey`、`Content-Length: 11` | 体 `b'teapot-body'` | 生成器给出的响应原样生效 |
| `/after` | `yield b'PART1-'` 后 `raise RuntimeError` | 1 次，**`200 OK`**，头只有 `Content-Type`（无 CL） | 事件：首块 `b'PART1-'` 正常取出 → 第二次迭代抛 `RuntimeError: BOOM after first yield`；返回类型 `_closeiter`；已收集体 `b'PART1-'` | **Bottle 无法兜底**，异常交驱动/服务器 |
| `/ok` | 正常 yield 两块 | `200 OK` | `b'chunk1-chunk2'` | 正常流式 |

`catchall=False` 对照：

- `/before`、`/empty-then-boom`：异常以原始类型从 `app(env, start_response)` 抛出，**`start_response` 调用 0 次**；
- `/raise-httperror`、`/yield-httpresponse`：不受影响（HTTPResponse 路径不依赖 catchall）；
- `/after`：与 `catchall=True` 完全相同——`200` 已提交，迭代期异常照样外抛。

### 6.2 真实 `wsgiref` 服务器 + 裸 socket 客户端（观测线缆报文）

在回环口启动两个 `wsgiref.simple_server.make_server`（分别 `catchall=True/False`），用原始 socket 发送 `GET ... HTTP/1.1` + `Connection: close` 并读至 EOF，同时把服务器 stderr 重定向捕获：

- `/before`（catchall=True）收到 921 字节完整报文，首行为 `HTTP/1.0 500 Internal Server Error`，含 `Content-Length: 746` 与完整错误页——**首字节前异常被 Bottle 改写为 500**。
- `/after` 收到 141 字节，即 §4.3 引用的 `200 OK` + 头 + `PART1-` 后 EOF；服务器 stderr 留下生成器 `RuntimeError: WIRE-BOOM after first yield` 的 traceback。
- `/ok` 收到 `200` + `ok-1ok-2`。
- `/before`（catchall=False）收到 219 字节：`HTTP/1.0 500`、`Content-Type: text/plain`、`Content-Length: 59`、wsgiref 通用提示页；stderr 记录穿过 `bottle.py:1087 → 1057 → 1022` 的原始 traceback。

> 注：报文状态行显示 `HTTP/1.0` 是 `wsgiref.handlers.BaseHandler.http_version = "1.0"`（`handlers.py:104`）的参考服务器行为，与客户端请求的 `HTTP/1.1` 无关；生产服务器会按实际协议生成状态行。

### 6.3 钩子时序与 DEBUG 信息泄露

- 事件顺序实测：`['before_request-hook', 'after_request-hook', 'gen-prologue(before first yield)', 'gen-resumed(after first yield)']`；`after_request` 钩子设置的 `X-After-Hook` 与生成器 prologue 设置的 `X-Gen-Prologue` 都出现在成功响应的头中。
- `bottle.debug(True)` 后重跑 `/before`：500 错误页中同时包含异常消息原文 `SECRET-DETAIL-xyz` 与 `Traceback (most recent call last)`，页面出现 `<h2>Exception:</h2>`、`<h2>Traceback:</h2>` 两段（模板条件见 `bottle.py:4503-4515`）。

### 6.4 仓库测试

```text
$ python3 -m unittest test.test_wsgi test.test_exc
................................................
----------------------------------------------------------------------
Ran 48 tests in 0.027s
OK
```

其中 `test/test_wsgi.py:144-156` 覆盖生成器回调（`/yield`、只 `yield` 空值的 `/yield_nothing` 与自定义头）；`TestCloseable`（`test/test_wsgi.py:201-243`）验证各类可关闭返回体（含列表/字符串/不可迭代的 `5` 触发 `_cast` 500、以及 `start_response` 注入崩溃）都会被关闭。

---

## 7. 边界与特例

1. **HEAD 请求与 100/101/204/304 状态**（`bottle.py:1059-1062`）：`_cast` 的 peek 仍然先执行（生成器 prologue 与首个块照常被取出），随后 `wsgi` 关闭返回迭代器并把 `out` 替换为 `[]`，首块被丢弃。因此这些情况下 peek 阶段的异常仍会变成 500；成功时生成器会被 `close()`。
2. **`start_response` 自身抛异常**：若服务器的 `start_response` 实现崩溃（测试工具 `test/tools.py:91-93` 有 `crash="start_response"` 注入），异常发生在 `wsgi` 的 try 内（`1066`），会被 `1070` 捕获并尝试用第二个 `start_response('500 ...', ..., sys.exc_info())` 发关键错误页（`1082`）；若服务器持续崩溃则该二次调用也会抛出，最终由服务器/宿主处理。
3. **自定义错误处理器只在提交前生效**：`@app.error(500)` 与 `error_handler` 机制只被 `_handle`（同步异常）和 `_cast`（peek 异常 / `HTTPError` 首元素）调用；S5 迭代期异常不经过任何 error handler。
4. **插件可能改变提交时点**：`Route.call` 经 `Route._make_callback` 逐层套用插件（`bottle.py:522-525`）。默认 JSON/Template 插件不消费生成器；但任何在 wrapper 内主动迭代/缓存返回值的插件，都会把"首块窥视"前移到 `route.call` 阶段，异常归属仍由 `_handle`/`_cast` 的既有规则决定，需逐插件确认。
5. **挂载的 WSGI 应用**（`Bottle._mount_wsgi`，`bottle.py:681-700`）：挂载包装器用一个拦截版 `start_response` 把子应用的状态/头收集进 `HTTPResponse rs`，再把 `rs.body` 与子应用返回体 `chain` 起来（`696-697`）。子应用内部同样经过它自己的 `_cast` peek 与提交；外层 Bottle 再对 `rs` 走一次 `HTTPResponse.apply`。上述"首字节前后"规则在两层中各自成立。
6. **关闭与资源清理**：WSGI 规范要求服务器在请求结束（含异常）后关闭带 `close` 的迭代器；Bottle 通过 `_closeiter` 保证生成器的 `close` 被调用（`bottle.py:1049-1050,2517-2530`）。若异常本身已在生成器内展开，其 `finally` 已执行；`close()` 对已终止生成器是幂等 no-op。
7. **线程/上下文**：`request`/`response` 是 `LocalRequest`/`LocalResponse` 线程局部代理（`bottle.py:1884-1894,4527,4531`），流式迭代发生在处理请求的同一线程内（同步 WSGI 服务器）；异步服务器适配器若以回调方式跨事件循环迭代，需以对应服务器的生命周期为准，但 Bottle 这层的异常归属结论不变。

---

## 8. 实践建议

1. **把所有"可能失败且需要返回规范错误"的准备工作放在第一个 `yield` 之前**：参数校验、鉴权、首段数据库/外部查询、响应状态与头的设置。这段代码运行在 `_cast` 的 peek 窗口内，异常会被 Bottle 转成错误页/自定义 error handler 响应，客户端拿到的仍是正确的 HTTP 错误状态。
2. **第一个 `yield` 即提交点**：若需要尽早发送响应头（SSE、长轮询、大文件开始），先在 prologue 设置好 `response.status`/`response.headers`，并立即 `yield` 一个**非空**初始块（空 `yield b''` 会被 peek 循环跳过）。
3. **首个 `yield` 之后不要再试图改变 HTTP 状态码或头**——`start_response` 已求值 `response.status_line` 与 `response.headerlist` 快照并交给服务器。需要报告流式中途错误时，使用应用层协议：SSE 的 `event: error` 帧、JSON 错误对象、约定的错误标记块，或利用 chunked 尾部；并在生成器内用 `try/except/finally` 自行记录与清理。
4. **需要服务端日志与自定义错误页时，注册 `@app.error(500)`**，在处理器中读取 `err.exception`、`err.traceback` 并写日志；不要依赖默认错误页在生产环境暴露细节，保持 `DEBUG=False`。
5. **理解部署服务器的截断表现**：生成器响应默认无 `Content-Length`；`wsgiref` 靠连接关闭定界且不自动 chunked，生产服务器通常使用 chunked/keep-alive。对完整性敏感的流，优先自行设置 `Content-Length`（仅当总长度可知）或使用分块/帧协议并在异常时显式终止。
6. **`catchall=False` 仅用于你确认外层有调试/中间件（如 wsgiref 服务器、调试代理）能接管异常并生成合适错误响应的场景**；否则预提交异常会以服务器默认 500 页兜底，且 Bottle 的自定义 error handler 不生效。
7. **资源清理放进生成器 `try/finally`**，不要依赖异常是否被 Bottle 捕获——首字节后的异常虽不被 Bottle 处理，但服务器仍会调用迭代器 `close()`，`finally` 是释放连接/文件/锁的可靠位置。

---

## 9. 附：可复现的最小验证脚本

```python
import sys, io
sys.path.insert(0, '/srv/fb2/morning2011/0217-bottle-4-606c3913')
import bottle
from wsgiref.util import setup_testing_defaults

app = bottle.Bottle()

@app.route('/before')
def before():
    raise RuntimeError('boom before first yield')
    yield b'never'                      # 让函数成为生成器

@app.route('/after')
def after():
    yield b'PART1-'                     # 第一个非空块会被 _cast 提前 peek
    raise RuntimeError('boom after first yield')
    yield b'PART2'

def drive(path):
    env = {}
    setup_testing_defaults(env)
    env['PATH_INFO'] = path
    env['REQUEST_METHOD'] = 'GET'
    env['wsgi.errors'] = io.StringIO()
    seen = []
    def start_response(status, headers, exc_info=None):
        seen.append(('start_response', status, list(headers)))
        return lambda data: None
    result = app(env, start_response)
    chunks = []
    try:
        for part in result:
            chunks.append(part)
    except Exception as e:
        seen.append(('iter-raised', f'{type(e).__name__}: {e}'))
    finally:
        if hasattr(result, 'close'):
            result.close()
    seen.append(('body', b''.join(chunks)[:80]))
    return seen

print(drive('/before'))   # -> [('start_response', '500 Internal Server Error', ...), ('body', b'\n<!DOCTYPE ...Unhandled exception...')]
print(drive('/after'))    # -> [('start_response', '200 OK', [('Content-Type', ...)]), ('body', b'PART1-'), ('iter-raised', 'RuntimeError: boom after first yield')]
```

真实线缆行为可用 `wsgiref.simple_server.make_server('127.0.0.1', 0, app)` 在线程中启动，再用 `socket.create_connection` 发送 `GET /after HTTP/1.1\r\nConnection: close\r\n\r\n` 并 `recv` 至 EOF 复现 §6.2 的报文。

---

## 10. 关键代码位置索引

| 内容 | 位置 |
|---|---|
| WSGI 入口与提交调用 | `bottle.py:1053-1087`（`start_response` 在 `1066`） |
| 请求处理、钩子时序、同步异常兜底 | `bottle.py:939-978` |
| 响应转型与生成器首块窥视/异常转换 | `bottle.py:980-1051`（peek `1021-1024`；peek 异常 `1032-1035`；类型分支 `1038-1048`；close 包装 `1049-1050`） |
| 迭代器 close 包装 / 安全关闭 | `bottle.py:2517-2539` |
| `HTTPResponse.apply` / `HTTPError` | `bottle.py:1901-1932` |
| `Response` 默认状态、`status_line`、`headerlist` | `bottle.py:1590-1745` |
| 默认错误页模板与 DEBUG 开关 | `bottle.py:4471`、`bottle.py:4484-4522`、`bottle.py:2841-2846` |
| 路由回调与插件包装 | `bottle.py:466-525`；默认插件 `bottle.py:624-627`；JSON 包装 `bottle.py:1962-1980` |
| 挂载 WSGI 应用的 `start_response` 拦截 | `bottle.py:681-700` |
| 官方文档的流式契约说明 | `docs/tutorial.rst:320-322` |
| wsgiref：`start_response` 仅存头 | `/usr/lib/python3.12/wsgiref/handlers.py:225-249` |
| wsgiref：首块 write 触发线缆提交 | `/usr/lib/python3.12/wsgiref/handlers.py:281-299,346-353` |
| wsgiref：迭代、异常关闭与错误页条件 | `/usr/lib/python3.12/wsgiref/handlers.py:128-149,173-196,382-404` |
| wsgiref：访问日志与 close 路径 | `/usr/lib/python3.12/wsgiref/simple_server.py:28-38,115-134` |
| 相关仓库测试 | `test/test_wsgi.py:144-156,201-243`、`test/test_exc.py`、`test/tools.py:89-121` |

---

## 附：生成与许可说明

本分析由 AI 助手（Claude Code，模型 `auto_model/urm`）在阅读本仓库源码并运行上述验证实验后撰写；所有时序结论均有对应代码行与可复现实验支撑，仓库代码未因本报告发生修改。依据仓库 `AGENTS.md` 的要求，本文档的全部内容以**公有领域（Public Domain，CC0 1.0）**方式贡献。
