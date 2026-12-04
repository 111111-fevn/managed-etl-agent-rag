FROM apache/doris:fe-3.0.8@sha256:749afa2be75cd58d54a0bdb3edaa805d5974646f67500f094912f8dbc4a96b8f

RUN sed -i 's/-Xmx8192m -Xms8192m/-Xmx1536m -Xms1536m/' /opt/apache-doris/fe/conf/fe.conf \
 && grep -F -- '-Xmx1536m -Xms1536m' /opt/apache-doris/fe/conf/fe.conf
