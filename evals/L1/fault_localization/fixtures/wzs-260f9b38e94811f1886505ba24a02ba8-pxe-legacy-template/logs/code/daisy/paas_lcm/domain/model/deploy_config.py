# Snippet extracted from daisy/paas_lcm/domain/model/deploy_config.py
# Partial file: NodeConfig constructor and OS installer classification methods.

class NodeConfig(object):
    def __init__(self, node):
        self._node = node

    def get_name(self) -> str:
        return self._node.get("name", "")

    def is_daisy_deploy_os(self) -> bool:
        LOG.info(f"check node {self.get_name()} os installer: "
                 f"{self._node.get('os_installer', '')}")
        return self._node.get("os_installer", "") == "daisy"

    def is_user_installed_os(self) -> bool:
        LOG.info(f"check node {self.get_name()} os installer: "
                 f"{self._node.get('os_installer', '')}")
        return self._node.get("os_installer", "") == "user"
