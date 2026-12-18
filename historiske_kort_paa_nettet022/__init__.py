"""Entry point for Historiske Kort På Nettet."""


def classFactory(iface):
    from .plugin import HistoriskeKortPaaNettet
    return HistoriskeKortPaaNettet(iface)
