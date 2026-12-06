# specflow 运行镜像：零运行时依赖（ADR-001），只需 Python 3.13。
# 构建上下文必须是仓库根目录：docker build -t specflow:dev .
FROM python:3.13-slim

WORKDIR /app

# 先装依赖清单再拷源码，源码改动可复用层缓存
COPY pyproject.toml README.md ./
COPY specflow ./specflow
RUN pip install --no-cache-dir .

# 目标仓库从挂载进来（compose 里挂 /workspace），容器内只做服务进程
WORKDIR /workspace

# 控制台默认仅本机绑定；容器内必须监听 0.0.0.0，
# 显式 allow-remote 由 compose 传入。令牌经 --token 固定，供 Prometheus 抓取。
EXPOSE 8030
ENTRYPOINT ["specflow"]
CMD ["web", "--host", "0.0.0.0", "--allow-remote"]
