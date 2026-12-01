"""Changing CIDR resets only that VLAN's IPAM records, without network access."""

import pytest
from netrix import models as m
from netrix import schemas
from netrix.ipam.service import observe
from sqlalchemy import select
from test_ipam_source_contract import network as network


@pytest.mark.parametrize("cidr", ["192.0.2.0/25", "192.0.2.128/25", "192.0.2.0/23"])
def test_prefix_change_removes_all_ips_and_cancels_old_jobs(admin_client, network, cidr):
    sf, vid, address_id, devices = network
    with sf() as db:
        vlan = db.get(m.VLAN, vid)
        payload = {key: getattr(vlan, key) for key in schemas.VLANInput.model_fields}
        other = m.VLAN(name="Other", vid=99, cidr="198.51.100.0/24", vrf_id=vlan.vrf_id)
        db.add(other)
        db.flush()
        keep = m.IPAddress(address="198.51.100.10", vlan_id=other.id, vrf_id=vlan.vrf_id)
        db.add(keep)
        db.add(m.IPAMResult(address_id=address_id))
        db.add(m.PingState(address_id=address_id, reachability="reachable"))
        jobs = [
            m.Job(kind=kind, target_id=target, status=status, active_key=f"{kind}:{target}")
            for kind, target, status in [
                ("ipam_discover", vid, "running"),
                ("ipam_ping", vid, "queued"),
                ("ipam_address_scan", address_id, "queued"),
                ("ipam_discover", other.id, "running"),
            ]
        ]
        db.add_all(jobs)
        db.commit()
        job_ids, keep_id = [j.id for j in jobs], keep.id
    response = admin_client.put(f"/api/v1/vlans/{vid}", json={**payload, "cidr": cidr})
    assert response.status_code == 200, response.text
    with sf() as db:
        assert db.get(m.VLAN, vid).cidr == cidr
        assert not list(db.scalars(select(m.IPAddress).where(m.IPAddress.vlan_id == vid)))
        assert not list(db.scalars(select(m.IPObservation).where(m.IPObservation.address_id == address_id)))
        assert not db.scalar(select(m.IPAMResult.id).where(m.IPAMResult.address_id == address_id))
        assert not db.scalar(select(m.PingState.id).where(m.PingState.address_id == address_id))
        assert db.get(m.IPAddress, keep_id)
        assert all(db.get(m.Device, device) for device in devices)
        assert db.get(m.Job, job_ids[0]).cancel_requested
        for job_id in job_ids[1:3]:
            job = db.get(m.Job, job_id)
            assert job.cancel_requested and job.status == "cancelled" and job.active_key is None
        assert not db.get(m.Job, job_ids[3]).cancel_requested
        assert len(list(db.scalars(select(m.Job)))) == 5  # No scan triggered by saving.


def test_overlap_rejected_without_deleting_ips(admin_client, network):
    sf, vid, address_id, _ = network
    with sf() as db:
        vlan = db.get(m.VLAN, vid)
        payload = {key: getattr(vlan, key) for key in schemas.VLANInput.model_fields}
        db.add(m.VLAN(name="Other", vid=99, cidr="192.0.3.0/24", vrf_id=vlan.vrf_id))
        db.commit()
    response = admin_client.put(f"/api/v1/vlans/{vid}", json={**payload, "cidr": "192.0.2.0/23"})
    assert response.status_code == 409
    with sf() as db:
        assert db.get(m.VLAN, vid).cidr == payload["cidr"]
        assert db.get(m.IPAddress, address_id)


def test_stale_collector_cannot_restore_ips_after_prefix_change(admin_client, network):
    sf, vid, _, _ = network
    with sf() as db:
        old = db.get(m.VLAN, vid)
        payload = {key: getattr(old, key) for key in schemas.VLANInput.model_fields}
        db.expunge(old)
    assert (
        admin_client.put(f"/api/v1/vlans/{vid}", json={**payload, "cidr": "192.0.2.0/25"}).status_code == 200
    )
    with sf() as db:
        assert observe(db, old, "192.0.2.10", "icmp", vid, {"reachability": "reachable"}) is None
        assert not list(db.scalars(select(m.IPAddress).where(m.IPAddress.vlan_id == vid)))
        fresh = db.get(m.VLAN, vid)
        assert observe(db, fresh, "192.0.2.10", "icmp", vid, {"reachability": "reachable"}) is not None


@pytest.mark.asyncio
async def test_prefix_change_during_ping_drops_inflight_results(admin_client, inventory, env, monkeypatch):
    from netrix import worker
    from netrix.ipam import adapters
    from test_ipam_workspace import prefix, timer_job

    vlan = prefix(admin_client, inventory)
    payload = {key: vlan[key] for key in schemas.VLANInput.model_fields}
    assert (
        admin_client.put(
            f"/api/v1/vlans/{vlan['id']}", json={**payload, "network_type": "public"}
        ).status_code
        == 200
    )
    task = timer_job("ipam_discover", vlan["id"])
    changed = False

    async def ping(address):
        nonlocal changed
        if not changed:
            changed = True
            response = admin_client.put(
                f"/api/v1/vlans/{vlan['id']}",
                json={**payload, "network_type": "public", "cidr": "192.0.2.0/29"},
            )
            assert response.status_code == 200, response.text
        return True

    monkeypatch.setattr(adapters, "ping", ping)
    await worker.execute(task["id"])
    with env() as db:
        assert not list(db.scalars(select(m.IPAddress).where(m.IPAddress.vlan_id == vlan["id"])))
        assert db.get(m.Job, task["id"]).status == "cancelled"


@pytest.mark.asyncio
async def test_sql_import_rechecks_reset_after_waiting_for_vrf(admin_client, network, monkeypatch):
    from netrix import services
    from netrix.ipam.sql_sources import scan_vlan
    from netrix.worker import Cancelled

    sf, vid, _, _ = network
    with sf() as db:
        vlan = db.get(m.VLAN, vid)
        payload = {key: getattr(vlan, key) for key in schemas.VLANInput.model_fields}
        job = m.Job(kind="ipam_discover", target_id=vid, status="running", active_key=f"ipam_discover:{vid}")
        db.add(job)
        db.commit()
        job_id = job.id
    original = services.lock_vrf
    changed = False

    def reset_while_waiting(db, vrf):
        nonlocal changed
        if not changed:
            changed = True
            response = admin_client.put(f"/api/v1/vlans/{vid}", json={**payload, "cidr": "192.0.2.0/25"})
            assert response.status_code == 200, response.text
        return original(db, vrf)

    monkeypatch.setattr(services, "lock_vrf", reset_while_waiting)
    with pytest.raises(Cancelled):
        await scan_vlan(job_id)
    with sf() as db:
        assert not list(db.scalars(select(m.IPAddress).where(m.IPAddress.vlan_id == vid)))
