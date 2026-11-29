# `snack_into_box` ACT Policy Import Example

`artifact.json` is a reference policy manifest for importing a real-robot SO-101 LeRobot ACT checkpoint (`format: "lerobot-act"`).

For normal operation, import local or Hugging Face checkpoints into `$NERV_HOME` via the NERV Policy Library (`nerv policy import` or Settings -> Library -> Policies) rather than placing weights inside this repository. To test this legacy example manifest directly, point `SO101_ACT_CHECKPOINT` at a matching pretrained checkpoint directory whose file SHA-256 hashes match `artifact.json`.
