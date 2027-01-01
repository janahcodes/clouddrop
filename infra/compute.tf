# Latest Amazon Linux 2023 AMI, looked up from AWS's public SSM parameter.
data "aws_ssm_parameter" "al2023" {
  name = "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-x86_64"
}

locals {
  fqdn = "${var.subdomain}.${var.hosted_zone_name}"
}

resource "aws_instance" "app" {
  ami                    = data.aws_ssm_parameter.al2023.value
  instance_type          = var.instance_type
  vpc_security_group_ids = [aws_security_group.web.id]
  iam_instance_profile   = aws_iam_instance_profile.app.name

  # The app's files are uploaded to the bucket (see app_files below) and copied
  # onto the instance at first boot; the whole app is too big for user_data's
  # 16 KB limit. user_data carries a fingerprint of the code, so changing the
  # code still replaces the instance with a fresh one running the new version.
  user_data = templatefile("${path.module}/user_data.sh.tftpl", {
    region     = var.region
    fqdn       = local.fqdn
    acme_email = var.acme_email
    bucket     = aws_s3_bucket.files.bucket
    app_hash   = local.app_hash
  })
  user_data_replace_on_change = true
  depends_on                  = [aws_s3_object.app]

  tags = { Name = "${var.project}-app" }

  lifecycle {
    # A newer AMI shouldn't silently replace the running server.
    ignore_changes = [ami]
  }
}

# The service's code, uploaded under "deploy/" in the same bucket. The lifecycle
# rules only expire "rooms/" and "capsules/", so these stay until the next apply or destroy.
locals {
  app_files = toset(concat(
    ["requirements.txt"],
    [for f in fileset("${path.module}/../app", "**") : "app/${f}"
    if endswith(f, ".py") || endswith(f, ".html")],
  ))
  app_hash = sha256(join(",", [for f in sort(tolist(local.app_files)) : filesha256("${path.module}/../${f}")]))
}

resource "aws_s3_object" "app" {
  for_each = local.app_files
  bucket   = aws_s3_bucket.files.bucket
  key      = "deploy/${each.value}"
  source   = "${path.module}/../${each.value}"
  etag     = filemd5("${path.module}/../${each.value}")
}
