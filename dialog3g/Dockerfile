ARG BUILD_FROM
FROM ${BUILD_FROM}

# Alpine 3.21 ships rtl_433 24.10. Protocol 260 that matched the stock
# Home Assistant add-on is 25.12, so build that tag.
RUN apk add --no-cache python3 librtlsdr rtl-sdr \
    && apk add --no-cache --virtual .build-deps \
        build-base cmake pkgconf librtlsdr-dev libusb-dev curl tar \
    && curl -fsSL -o /tmp/rtl433.tar.gz \
        https://github.com/merbanan/rtl_433/archive/refs/tags/25.12.tar.gz \
    && tar -xzf /tmp/rtl433.tar.gz -C /tmp \
    && sed -i 's/add_definitions(-fanalyzer)/# analyzer disabled/' /tmp/rtl_433-25.12/CMakeLists.txt \
    && cmake -S /tmp/rtl_433-25.12 -B /tmp/rtl433-build \
        -DCMAKE_BUILD_TYPE=Release \
        -DENABLE_SOAPYSDR=OFF \
        -DBUILD_TESTING=OFF \
    && cmake --build /tmp/rtl433-build -j"$(getconf _NPROCESSORS_ONLN)" \
    && cmake --install /tmp/rtl433-build \
    && rm -rf /tmp/rtl_433-25.12 /tmp/rtl433-build /tmp/rtl433.tar.gz \
    && apk del .build-deps

COPY dialog3g.py /dialog3g.py
COPY run.sh /run.sh
RUN chmod a+x /run.sh

CMD ["/run.sh"]
