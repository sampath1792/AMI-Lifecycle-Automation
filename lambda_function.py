"""
Lambda Function: AMI Lifecycle Cleanup
- Keeps only N latest AMIs (default 2) per region/account
- Deregisters older AMIs
- Deletes associated snapshots (if enabled)
"""

import boto3
import logging
from datetime import datetime
from collections import defaultdict
import os

# --- Logging setup ---
logger = logging.getLogger()
logger.setLevel(logging.INFO)

# --- Config from environment variables ---
KEEP_COUNT = int(os.environ.get("KEEP_COUNT", "2"))       # How many AMIs to keep
DRY_RUN = os.environ.get("DRY_RUN", "true").lower() == "true"
DELETE_SNAPSHOTS = os.environ.get("DELETE_SNAPSHOTS", "false").lower() == "true"

# --- Tag used to identify lifecycle AMIs ---
TAG_KEY = "CreatedBy"
TAG_VALUE = "AMILifecycle"


def creation_date(image):
    """Convert AMI creation date string into datetime."""
    return datetime.fromisoformat(image["CreationDate"].replace("Z", "+00:00"))


def list_snapshots(image):
    """Extract snapshot IDs associated with an AMI."""
    snaps = []
    for mapping in image.get("BlockDeviceMappings", []):
        ebs = mapping.get("Ebs")
        if ebs and "SnapshotId" in ebs:
            snaps.append(ebs["SnapshotId"])
    return snaps


def lambda_handler(event=None, context=None):
    logger.info("=== AMI Lifecycle Cleanup Lambda started ===")
    logger.info(f"Settings: KEEP_COUNT={KEEP_COUNT}, DRY_RUN={DRY_RUN}, DELETE_SNAPSHOTS={DELETE_SNAPSHOTS}")

    ec2_global = boto3.client("ec2")
    regions = [r["RegionName"] for r in ec2_global.describe_regions()["Regions"]]

    overall_results = {}

    for region_name in regions:
        ec2 = boto3.client("ec2", region_name=region_name)

        # Get all lifecycle AMIs in this region
        images = ec2.describe_images(
            Owners=["self"],
            Filters=[{"Name": f"tag:{TAG_KEY}", "Values": [TAG_VALUE]}],
        )["Images"]

        logger.info(f"{region_name}: Found {len(images)} AMIs tagged {TAG_KEY}={TAG_VALUE}")

        if not images:
            overall_results[region_name] = {"kept": [], "deregistered": [], "deleted_snapshots": []}
            continue

        # Sort newest → oldest
        images.sort(key=creation_date, reverse=True)
        to_keep = images[:KEEP_COUNT]
        to_delete = images[KEEP_COUNT:]

        results = {"kept": [i["ImageId"] for i in to_keep], "deregistered": [], "deleted_snapshots": []}

        if not to_delete:
            logger.info(f"{region_name}: Only {len(to_keep)} AMIs present. Nothing to delete.")
        else:
            logger.info(f"{region_name}: Keeping {results['kept']}, will clean up {[i['ImageId'] for i in to_delete]}")

        # Snapshot usage map across account
        all_images = ec2.describe_images(Owners=["self"])["Images"]
        snapshot_map = defaultdict(set)
        for img in all_images:
            for sid in list_snapshots(img):
                snapshot_map[sid].add(img["ImageId"])

        # Process deletions
        for img in to_delete:
            ami_id = img["ImageId"]
            if DRY_RUN:
                logger.info(f"[DRY_RUN] {region_name}: Would deregister {ami_id}")
            else:
                try:
                    ec2.deregister_image(ImageId=ami_id)
                    results["deregistered"].append(ami_id)
                    logger.info(f"{region_name}: Deregistered {ami_id}")
                except Exception as e:
                    logger.error(f"{region_name}: Failed to deregister {ami_id}: {str(e)}")

            if DELETE_SNAPSHOTS:
                for sid in list_snapshots(img):
                    if any(imgid not in results["deregistered"] for imgid in snapshot_map[sid]):
                        logger.info(f"{region_name}: Snapshot {sid} still in use, skipping")
                        continue
                    if DRY_RUN:
                        logger.info(f"[DRY_RUN] {region_name}: Would delete snapshot {sid}")
                    else:
                        try:
                            ec2.delete_snapshot(SnapshotId=sid)
                            results["deleted_snapshots"].append(sid)
                            logger.info(f"{region_name}: Deleted snapshot {sid}")
                        except Exception as e:
                            logger.warning(f"{region_name}: Failed deleting snapshot {sid}: {str(e)}")

        overall_results[region_name] = results

    logger.info("=== AMI Lifecycle Cleanup Lambda finished ===")
    return overall_results
