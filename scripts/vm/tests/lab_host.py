"""What the real-VM acceptance tests ask the host about the lab under `root`."""
import vmctl


def host_vms(root):
    """Every VM in the lab's own Tart home, by name, with its state."""
    findings = []
    config = vmctl.load_config(root / vmctl.DEFAULT_CONFIG, root, findings)
    tool, _ = vmctl.resolve_tart(root, config, vmctl.Host(), findings)
    assert not findings, findings
    return vmctl.make_tart(tool, config, root).vms()
