# 电脑自带的内网节点

电脑不用装 Tailscale 也能进自建内网。这里是 Tailscale 官方的用户态实现(tsnet)包的一层薄壳:不要管理员权限、
不加网卡、和已经开着的 VPN 不打架。管它的是 `core/tailnet_node.py`,什么时候用它见 `core/tailnet_self_join.py`。
手机(`phone/companions/tailscale`)、手表(`tailnet/`)的 App 里各带着同一个核心。

唯一绕不开的是**会合点**:一台能从外网访问的 Headscale(`deploy/headscale/`),两边靠它知道对方此刻在哪。
数据不经过它,设备之间直连;打不通时才经它带的中继转,转的也是密文。

## 随仓库带的程序

`bin/galaxy-tailnet-windows-amd64.xz`,第一次用时解开到数据目录。改了源码或升级 tsnet 之后重新打包:

```bash
cd tailnet && ./pack.sh
```

别的系统编一份放进 `bin/`(不进仓库),没有时照旧用系统里装的 Tailscale 客户端:

```bash
CGO_ENABLED=0 go build -trimpath -buildvcs=false -ldflags="-s -w" -o bin/galaxy-tailnet-$(go env GOOS)-$(go env GOARCH) .
```
