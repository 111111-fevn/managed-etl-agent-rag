# Linux/amd64 delivery; the runtime contract requires Java 17.
FROM eclipse-temurin:17.0.15_6-jre-jammy
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates && rm -rf /var/lib/apt/lists/*
WORKDIR /opt
RUN curl -fSL --retry 3 https://archive.apache.org/dist/seatunnel/2.3.12/apache-seatunnel-2.3.12-bin.tar.gz -o seatunnel.tar.gz \
 && echo 'f77f85195429db39367447f2cb1cb90ba5663c268e606c58eb077cbd7d984e2de06638f18e000658f553a68fcbe6435c9020a0820cd137eb7bea65063c2ff1fa  seatunnel.tar.gz' | sha512sum -c - \
 && tar xzf seatunnel.tar.gz && mv apache-seatunnel-2.3.12 seatunnel && rm seatunnel.tar.gz
WORKDIR /opt/seatunnel
RUN curl -fSL --retry 3 https://repo.maven.apache.org/maven2/org/apache/seatunnel/connector-jdbc/2.3.12/connector-jdbc-2.3.12.jar -o connectors/connector-jdbc-2.3.12.jar \
 && curl -fSL --retry 3 https://repo.maven.apache.org/maven2/org/apache/seatunnel/connector-doris/2.3.12/connector-doris-2.3.12.jar -o connectors/connector-doris-2.3.12.jar \
 && curl -fSL --retry 3 https://repo.maven.apache.org/maven2/org/apache/seatunnel/connector-http-base/2.3.12/connector-http-base-2.3.12.jar -o connectors/connector-http-base-2.3.12.jar \
 && curl -fSL --retry 3 https://repo.maven.apache.org/maven2/org/apache/seatunnel/connector-file-local/2.3.12/connector-file-local-2.3.12.jar -o connectors/connector-file-local-2.3.12.jar \
 && curl -fSL --retry 3 https://repo.maven.apache.org/maven2/org/postgresql/postgresql/42.7.7/postgresql-42.7.7.jar -o lib/postgresql-42.7.7.jar \
 && curl -fSL --retry 3 https://repo.maven.apache.org/maven2/com/mysql/mysql-connector-j/8.0.33/mysql-connector-j-8.0.33.jar -o lib/mysql-connector-j-8.0.33.jar \
 && printf '%s\n' '97aacc31b8353bd21fb914d4df2c9947d64b2e82  connectors/connector-jdbc-2.3.12.jar' '380fc6200ee7eb32266f0bb07e8ba2dfb11c8ee5  connectors/connector-doris-2.3.12.jar' '8107813d6c987de4bd7769713aac44f2815ebf96  connectors/connector-http-base-2.3.12.jar' 'e3d36a49c32af13500562a6312159692cbb4f9e5  connectors/connector-file-local-2.3.12.jar' '67f8093e8d8104c74bbf588392ac3229803f5d17  lib/postgresql-42.7.7.jar' '9e64d997873abc4318620264703d3fdb6b02dd5a  lib/mysql-connector-j-8.0.33.jar' | sha1sum -c -
ENV JAVA_TOOL_OPTIONS="-Dfile.encoding=UTF-8"
EXPOSE 5801 8080
CMD ["bash", "bin/seatunnel-cluster.sh"]
