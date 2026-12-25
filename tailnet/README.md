# 电脑自带的内网节点

电脑不用装 Tailscale 也能进内网。这里是 Tailscale 官方的用户态实现(tsnet)包的一层薄壳:不要管理员权限、
不加网卡、和已经开着的 VPN 不打架。管它的是 `core/tailnet_node.py`,什么时候用它见 `core/tailnet_self_join.py`。
手机(`phone/companions/tailscale`)、手表(`tailnet/`)的 App 里各带着同一个核心,**三处的版本要一起升**:手表停在 1.102.5 时和这里的 1.106.4 握手不成,进了网也连不上。

唯一绕不开的是**会合点**,两边靠它知道对方此刻在哪。数据不经过它,设备之间直连;打不通时才经中继转,转的也是密文。二选一:

- **Tailscale 官方账号**(默认,不用服务器,个人免费):对智能体说「我要让手机、手表出门也能连」,登录页会在这台电脑的浏览器里打开;
  之后在手机的「跨设备」页点「去登录」,用同一个账号;手表在「设置」里点「出门也能连」,登录页也在这台电脑上打开(手表没有浏览器),点一下确认。官方的登录默认 180 天过期,到时两边会再请人登录一次;
  不想再登,在 Tailscale 网页后台给这两台设备关掉 key expiry。
- **自己的 Headscale**(`deploy/headscale/`,要一台能从外网访问的机器):配好后不用登录,钥匙由电脑发。

## 随仓库带的程序

`bin/galaxy-tailnet-windows-amd64.xz`,第一次用时解开到数据目录。改了源码或升级 tsnet 之后重新打包:

```bash
cd tailnet && ./pack.sh
```

别的系统编一份放进 `bin/`(不进仓库),没有时照旧用系统里装的 Tailscale 客户端:

```bash
CGO_ENABLED=0 go build -trimpath -buildvcs=false -ldflags="-s -w" -o bin/galaxy-tailnet-$(go env GOOS)-$(go env GOARCH) .
```
