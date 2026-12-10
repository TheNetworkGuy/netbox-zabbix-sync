from netbox_zabbix_sync.modules.extensions.base_extension import ExtensionConfig

from .extension import SiteHostExtension

extension_config = ExtensionConfig(
    name="site_host", enabled=True, extension=SiteHostExtension
)

__all__ = ["SiteHostExtension", "extension_config"]
