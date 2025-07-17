from pathlib import Path


def test_import_package():
    """Verify we can import the main package"""
    import esa_pds4_packager


def test_has_version():
    """Check that the package has an accesible __version__"""
    import esa_pds4_packager

    version = esa_pds4_packager.__version__


def test_can_package():
    """Verify we can create a PDS4Packager instance"""
    from esa_pds4_packager import PDS4Packager

    packager = PDS4Packager()
    packager.ensure_installed()
    packager.sync()
    packager.validate_archive(Path(__file__).parent / "data")
