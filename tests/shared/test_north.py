import os

from perotf_utils import north


def _cwd(monkeypatch, path):
    monkeypatch.setattr(os, "getcwd", lambda: path)


def test_unpacked_repo(monkeypatch):
    _cwd(monkeypatch, "/home/jovyan/uploads/up123/apps/Global_analyzer")
    assert north.get_upload_id() == "up123"
    assert north.get_uploads_path() == "uploads/up123/apps"


def test_git_cloned_repo_keeps_the_repo_folder(monkeypatch):
    """The fixed-depth walk used to return 'Voila-Apps-V2' as the upload id."""
    _cwd(monkeypatch, "/home/jovyan/uploads/up123/Voila-Apps-V2/apps/Global_analyzer")
    assert north.get_upload_id() == "up123"
    assert north.get_uploads_path() == "uploads/up123/Voila-Apps-V2/apps"


def test_upload_named_uploads_does_not_shadow_the_mount(monkeypatch):
    _cwd(monkeypatch, "/home/jovyan/uploads/uploads/apps/Global_analyzer")
    assert north.get_upload_id() == "uploads"
    assert north.get_uploads_path() == "uploads/uploads/apps"


def test_projects_mount_of_nomad_2_0_2(monkeypatch):
    """NOMAD 2.0.2 mounts an upload at projects/<upload_id>, no longer uploads/<name>-<id>."""
    _cwd(monkeypatch, "/home/jovyan/projects/tkdvmzhrTFG1LhNeVxdz2A/Voila-Apps-V2/apps/JV-Analysis")
    assert north.get_upload_id() == "tkdvmzhrTFG1LhNeVxdz2A"
    assert north.get_uploads_path() == "projects/tkdvmzhrTFG1LhNeVxdz2A/Voila-Apps-V2/apps"


def test_projects_mount_with_an_unpacked_repo(monkeypatch):
    _cwd(monkeypatch, "/home/jovyan/projects/up123/apps/Global_analyzer")
    assert north.get_upload_id() == "up123"
    assert north.get_uploads_path() == "projects/up123/apps"


def test_upload_named_like_a_mount_does_not_shadow_the_projects_mount(monkeypatch):
    _cwd(monkeypatch, "/home/jovyan/projects/up123/uploads/apps/Global_analyzer")
    assert north.get_upload_id() == "up123"
    assert north.get_uploads_path() == "projects/up123/uploads/apps"


def test_windows_separators(monkeypatch):
    _cwd(monkeypatch, r"C:\home\jovyan\uploads\up123\apps\Global_analyzer")
    assert north.get_uploads_path() == "uploads/up123/apps"


def test_outside_an_uploads_mount_falls_back(monkeypatch):
    _cwd(monkeypatch, "/work/repo/apps/Global_analyzer")
    assert north.get_upload_id() == "repo"
    assert north.get_uploads_path() == "uploads/repo/apps"


def test_get_current_user(monkeypatch):
    monkeypatch.delenv("NOMAD_CLIENT_USER", raising=False)
    assert north.get_current_user() == ""
    monkeypatch.setenv("NOMAD_CLIENT_USER", "jdoe")
    assert north.get_current_user() == "jdoe"
