def classFactory(iface):
    from .plugin import AltanMcpPlugin
    return AltanMcpPlugin(iface)
