# The base image is chosen here rather than in build.yaml, which Home Assistant
# is phasing out. BUILD_ARCH is passed by the Supervisor (amd64, aarch64).
ARG BUILD_ARCH=amd64
FROM ghcr.io/home-assistant/${BUILD_ARCH}-base-python:3.13-alpine3.22

# libusb for pyusb (used by rflib), git to fetch py-rfcat-cli.
RUN apk add --no-cache libusb git

# The add-on build context is this folder only, so the CLI code is fetched
# from GitHub. Pin it to the release tag matching `version` in config.yaml
# (for example v0.2.0) so a rebuild can't silently reuse or pick up other code.
# Under test it points at the PR branch; bump `version` to force a rebuild.
ARG RFCAT_CLI_REF=ha-addon
RUN git clone --depth 1 --branch "${RFCAT_CLI_REF}" \
        https://github.com/DarwinInnovation/py-rfcat-cli /opt/py-rfcat-cli \
    && pip install --no-cache-dir "pyyaml>=6,<7" "paho-mqtt>=2,<3" "rfcat==2.0.1"

COPY run.sh /run.sh
RUN chmod a+x /run.sh

CMD ["/run.sh"]
