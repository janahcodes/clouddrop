# The instance role is the only identity the running service has. It can
# list, read, write and delete objects under "rooms/" and "capsules/" in
# exactly one bucket, read its own code under "deploy/", and nothing else.
# Listing "capsules/" also matters for a plain room: without it, S3 answers
# "access denied" instead of "not found" when the service checks for room.json.

data "aws_iam_policy_document" "ec2_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ec2.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "app" {
  name               = "${var.project}-instance-role"
  assume_role_policy = data.aws_iam_policy_document.ec2_assume.json
}

data "aws_iam_policy_document" "app" {
  statement {
    sid       = "ListRoomFiles"
    actions   = ["s3:ListBucket"]
    resources = [aws_s3_bucket.files.arn]
    condition {
      test     = "StringLike"
      variable = "s3:prefix"
      values   = ["rooms/*", "capsules/*", "deploy/*"]
    }
  }

  statement {
    sid     = "ReadWriteRoomFiles"
    actions = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"]
    resources = [
      "${aws_s3_bucket.files.arn}/rooms/*",
      "${aws_s3_bucket.files.arn}/capsules/*",
    ]
  }

  statement {
    sid       = "ReadAppCode"
    actions   = ["s3:GetObject"]
    resources = ["${aws_s3_bucket.files.arn}/deploy/*"]
  }
}

resource "aws_iam_role_policy" "app" {
  name   = "${var.project}-s3-only"
  role   = aws_iam_role.app.id
  policy = data.aws_iam_policy_document.app.json
}

resource "aws_iam_instance_profile" "app" {
  name = "${var.project}-instance-profile"
  role = aws_iam_role.app.name
}
