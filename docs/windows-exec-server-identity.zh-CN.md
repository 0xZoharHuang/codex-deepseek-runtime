# Windows 原生 exec-server 执行身份

宿主先用 Windows 的受信登录机制，在所选普通账号下启动 CDS 发行清单固定的 `bin/codex.exe exec-server`。进程主 token 决定执行身份。把 exec-server 绑定到专属的已鉴权端点，随后调用 app-server 的 `environment/add` 注册其 `environmentId` 与 `execServerUrl`。线程或回合选择这个已注册环境。需要访问凭据的由宿主管理并使用协议支持的鉴权字段，避免把密码或 token 放进命令参数。远程端点使用经认证的安全通道。

`environment/add` 及运行命令的协议字段没有 Windows 用户名／密码切换功能。环境 ID 是执行端点选择。原生提升权限沙箱的受管账号另属于既有 Windows 沙箱，只在受管理的沙箱执行下有效。共享一个执行端点的客户端也不会因为传入不同名字就切换 Windows 账号。

原生 exec-server 控制器应保存 session 和 process ID，按同一拥有者的连接、session 调用读取及终止接口，并用终态回执或持有的原生进程句柄核对退场。宿主保持各员工的访问凭据、环境注册表和退出回收边界独立。CDS 主入口不把 `exec-server` 暴露成另一个模型入口。部署使用发行清单中匹配的原生执行文件。[固定实现](https://github.com/openai/codex/tree/fe136d4e70ef2b5bbed40a2d22b3aabf267796d3/codex-rs/exec-server)
