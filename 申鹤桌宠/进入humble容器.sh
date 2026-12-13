#!/bin/bash
# 仅由用户点击菜单时启动容器；退出终端不会停止容器。
if ! state=$(docker inspect --format '{{.State.Running}}' humble); then
    echo '无法读取 humble 容器，请检查 Docker 服务和当前用户权限。'
    exit 1
fi
if [ "$state" != true ]; then
    echo '正在启动 humble 容器……'
    if ! docker start humble; then
        echo 'humble 容器启动失败，请查看上面的错误。'
        exit 1
    fi
fi
echo '正在进入 humble 容器，输入 exit 返回主机。'
if [ -n "$DISPLAY" ]; then
    if xhost +SI:localuser:root; then
        exec docker exec -it -e DISPLAY="$DISPLAY" humble /bin/bash
    fi
    echo '图形授权失败，仍可使用容器命令行。'
fi
docker exec -it humble /bin/bash
