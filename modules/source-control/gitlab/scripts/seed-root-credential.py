#!/usr/bin/env python3
"""Keep the initial GitLab break-glass credential entirely on the managed host."""

import argparse
import json
import secrets as random_secrets
import subprocess
import uuid

import boto3
from botocore.exceptions import ClientError


def seed(environment, region):
    client = boto3.client("secretsmanager", region_name=region)
    name = f"adp/{environment}/gitlab-root-password"
    try:
        value = client.get_secret_value(SecretId=name)["SecretString"]
    except ClientError as error:
        if error.response["Error"]["Code"] != "ResourceNotFoundException":
            raise
        # Terraform must already own the container. A stable version makes
        # competing initial seeders converge on one credential.
        candidate = random_secrets.token_urlsafe(48)
        try:
            client.put_secret_value(SecretId=name, SecretString=candidate, ClientRequestToken=str(uuid.uuid5(uuid.NAMESPACE_URL, name + "/initial-v1")))
        except client.exceptions.ResourceExistsException:
            pass
        value = client.get_secret_value(SecretId=name)["SecretString"]
    if not isinstance(value, str) or len(value) < 24 or any(c.isspace() for c in value):
        raise ValueError("Existing break-glass credential requires reviewed recovery")
    subprocess.run(["gitlab-rails", "runner", """
value = JSON.parse(STDIN.read).fetch('password')
user = User.find_by!(username: 'root')
raise 'Unexpected break-glass identity' unless user.admin?
unless user.valid_password?(value)
  user.update!(password: value, password_confirmation: value)
end
raise 'Break-glass credential failed readback' unless user.reload.valid_password?(value)
"""], input=json.dumps({"password": value}), check=True, capture_output=True, text=True)
    print("Break-glass credential stored and verified without disclosure.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--environment", required=True, choices=("dev", "test", "prod"))
    parser.add_argument("--region", required=True)
    args = parser.parse_args()
    seed(args.environment, args.region)
