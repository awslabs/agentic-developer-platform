"""Reviewed historical bootstrap code: every cluster mutation requires a journal.

This qualification is intentionally finite. The public-network path only reads
AWS before BootstrapAuthorityFactory/TemporaryAuthority durably establishes the
bootstrap journal. Gateway separately requires that no such journal, network
intent, reservation, component, membership or completed artifact exists, after
all original execution and session authority has expired. An empty directory or
an empty cloud listing cannot qualify this boundary.
"""

SOURCE_REVISION = "12bf1c9fbe5792670996733007a2528eec763cd9"
SOURCE_HASHES = {
    "workspace_provisioning/runtime.py": "da5d0c6c735d003976fbdc2ba2569deafb40aad9afbff2b074b2e3aae9d3475b",
    "workspace_provisioning/bootstrap_runtime.py": "784527077429b0041d50e802bdcee12fe008bfc087a930bd4988dc870c308c96",
    "workspace_provisioning/network.py": "84d124c105b5c3564f3b9c647bc646889a7b69b3ecd3212bc8ffc09387d70433",
    "workspace_provisioning/credentials.py": "14d0c70d973645873299f7ab3fb2ddacb1bdc82efef80ee4d7f26e9a7761cfd6",
    "workspace_provisioning/cluster_clients.py": "f7eed9c543f390a9dd79e466b5962ae478087ff25cbd2b3b7fd94ad271cb3fc6",
    "workspace_provisioning/process.py": "b16587aef5a5eae589af5fc71e5f44a6ab3f14875f4e295a1bba8a951163de4f",
    "workspace_bootstrap/superplane_bootstrap/workspace.py": "2f6ca486ad84c7c8a1e7c61130e25fa6281f4435f17307957a9399eeabbf7348",
    "workspace_bootstrap/superplane_bootstrap/authority_runtime.py": "9538408f2d93dfdececd7773ea86920f6d01a81eb7bf9b641b12af04bd7e4fac",
    "workspace_bootstrap/superplane_bootstrap/temporary_authority.py": "e8d0d9778e92c595a821cee0c311ddd5908d35b2b122b7a8b0c53a32379634e6",
    "workspace_bootstrap/superplane_bootstrap/authority_journal.py": "b9e822b50da2787ad85b24c9fba9f30fbd4fde6c457a7ea6c4d3e9b5d6b590a1",
    "workspace_bootstrap/superplane_bootstrap/authority_backend.py": "8e2dc3cc77e6eaa57aeac9df80b0908ac4e0d6cab2353d38c41d87009ab87c94",
    "workspace_bootstrap/superplane_bootstrap/adapters.py": "a815944003c545b49781b9f89a8e2efb5d937ac092a725c0b0c5cd125d34f06c",
    "workspace_bootstrap/superplane_bootstrap/registry.py": "d0accd4bf212c41bcaf4d8a95adbe767c9b49ab17babc29833acc14285a110b5",
}

SOURCE_IMAGE_DIGEST = "sha256:45349b74b297f367863ce368932b31d9a35c90ba728b8316db6a4bac94e9a8b0"

# The first recovered worker adds receipt-bound scratch selection and diagnostic
# chaining. Its public-network mutation barrier is unchanged: a registration
# reservation can be released on refusal, but every cloud/Kubernetes mutation
# requires a durable authority/effect journal which is never deleted here.
QUALIFIED_SOURCES = {
    SOURCE_IMAGE_DIGEST: {"revision": SOURCE_REVISION, "hashes": SOURCE_HASHES},
    "sha256:f0870380df7e74dabcd61e704b85e69cbabe6e2e821114c262d73c7498ebc2d4": {
        "revision": "95fe5b9ed65e591a341baba74bcceacdedaebb29",
        "hashes": {
            "workspace_provisioning/runtime.py": "04ae9dceaecbf10fbfc7508969823ce7db88a31d18844b981b6b991a44fbfd05",
            "workspace_provisioning/bootstrap_runtime.py": "784527077429b0041d50e802bdcee12fe008bfc087a930bd4988dc870c308c96",
            "workspace_provisioning/network.py": "84d124c105b5c3564f3b9c647bc646889a7b69b3ecd3212bc8ffc09387d70433",
            "workspace_provisioning/credentials.py": "14d0c70d973645873299f7ab3fb2ddacb1bdc82efef80ee4d7f26e9a7761cfd6",
            "workspace_provisioning/cluster_clients.py": "f7eed9c543f390a9dd79e466b5962ae478087ff25cbd2b3b7fd94ad271cb3fc6",
            "workspace_provisioning/process.py": "c95be08f81b1faf384adb55f3bf30bcbd935c7046fd56e2d492e048c12e795d2",
            "workspace_bootstrap/superplane_bootstrap/workspace.py": "2f6ca486ad84c7c8a1e7c61130e25fa6281f4435f17307957a9399eeabbf7348",
            "workspace_bootstrap/superplane_bootstrap/authority_runtime.py": "9538408f2d93dfdececd7773ea86920f6d01a81eb7bf9b641b12af04bd7e4fac",
            "workspace_bootstrap/superplane_bootstrap/temporary_authority.py": "e8d0d9778e92c595a821cee0c311ddd5908d35b2b122b7a8b0c53a32379634e6",
            "workspace_bootstrap/superplane_bootstrap/authority_journal.py": "b9e822b50da2787ad85b24c9fba9f30fbd4fde6c457a7ea6c4d3e9b5d6b590a1",
            "workspace_bootstrap/superplane_bootstrap/authority_backend.py": "8e2dc3cc77e6eaa57aeac9df80b0908ac4e0d6cab2353d38c41d87009ab87c94",
            "workspace_bootstrap/superplane_bootstrap/adapters.py": "a815944003c545b49781b9f89a8e2efb5d937ac092a725c0b0c5cd125d34f06c",
            "workspace_bootstrap/superplane_bootstrap/registry.py": "d0accd4bf212c41bcaf4d8a95adbe767c9b49ab17babc29833acc14285a110b5",
            "workspace_provisioning/bootstrap_retry.py": "dbd309db7bb4d0bf6e7c89efdb861236a81a4d6d60a8635806ce2269f9e373d7",
        },
    },
}


# Credential-refresh refusal occurred before this image created a new journal.
# Its retained-journal retry is separately anchored to the prior native revocation.
QUALIFIED_SOURCES["sha256:d78d5632848e47507db4a90b504c49b7108b168e41c92da721fe5ceec025ce64"] = {
    "revision": "119078f1598d3114133367fc0bc2d6593ed96b5d",
    "hashes": {
        "workspace_provisioning/runtime.py": "04ae9dceaecbf10fbfc7508969823ce7db88a31d18844b981b6b991a44fbfd05",
        "workspace_provisioning/bootstrap_runtime.py": "784527077429b0041d50e802bdcee12fe008bfc087a930bd4988dc870c308c96",
        "workspace_provisioning/network.py": "84d124c105b5c3564f3b9c647bc646889a7b69b3ecd3212bc8ffc09387d70433",
        "workspace_provisioning/credentials.py": "14d0c70d973645873299f7ab3fb2ddacb1bdc82efef80ee4d7f26e9a7761cfd6",
        "workspace_provisioning/cluster_clients.py": "f7eed9c543f390a9dd79e466b5962ae478087ff25cbd2b3b7fd94ad271cb3fc6",
        "workspace_provisioning/process.py": "c95be08f81b1faf384adb55f3bf30bcbd935c7046fd56e2d492e048c12e795d2",
        "workspace_bootstrap/superplane_bootstrap/workspace.py": "2f6ca486ad84c7c8a1e7c61130e25fa6281f4435f17307957a9399eeabbf7348",
        "workspace_bootstrap/superplane_bootstrap/authority_runtime.py": "9538408f2d93dfdececd7773ea86920f6d01a81eb7bf9b641b12af04bd7e4fac",
        "workspace_bootstrap/superplane_bootstrap/temporary_authority.py": "e8d0d9778e92c595a821cee0c311ddd5908d35b2b122b7a8b0c53a32379634e6",
        "workspace_bootstrap/superplane_bootstrap/authority_journal.py": "b9e822b50da2787ad85b24c9fba9f30fbd4fde6c457a7ea6c4d3e9b5d6b590a1",
        "workspace_bootstrap/superplane_bootstrap/authority_backend.py": "8e2dc3cc77e6eaa57aeac9df80b0908ac4e0d6cab2353d38c41d87009ab87c94",
        "workspace_bootstrap/superplane_bootstrap/adapters.py": "a815944003c545b49781b9f89a8e2efb5d937ac092a725c0b0c5cd125d34f06c",
        "workspace_bootstrap/superplane_bootstrap/registry.py": "d0accd4bf212c41bcaf4d8a95adbe767c9b49ab17babc29833acc14285a110b5",
        "workspace_provisioning/bootstrap_retry.py": "c71af4ba34efee2df072d0c4069ab730168f0a3961403a8882fc1c2b68cb4c84",
    },
}


def qualified_source(image):
    return QUALIFIED_SOURCES.get(image.rsplit("@", 1)[-1])
