FROM python:3.12-alpine

# tcpdump 仅用于被动嗅探 token；网络拉不动包时可 --build-arg WITH_TCPDUMP=0 跳过
ARG WITH_TCPDUMP=1
RUN if [ "$WITH_TCPDUMP" = "1" ]; then \
      sed -i 's|dl-cdn.alpinelinux.org|mirrors.aliyun.com|g' /etc/apk/repositories && \
      ( apk add --no-cache tcpdump || \
        ( sed -i 's|https://mirrors.aliyun.com|http://mirrors.aliyun.com|g' /etc/apk/repositories && \
          apk add --no-cache tcpdump ) ) ; \
    fi

WORKDIR /app
COPY app.py ./
# config.json 由 install.sh 生成并 bind mount 挂进容器，不打进镜像

EXPOSE 8088
CMD ["python3", "-u", "app.py"]
