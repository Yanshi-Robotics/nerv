# Supervise a spoken snack handover

The SO-101 native runner accepts an evaluated SmolVLA bundle from the course's EP21 handover evaluation. Its three saved Chinese instructions select the snack. The camera observations determine whether the arm waits, approaches, follows the palm to a new location or returns a held package. Input consists of top and wrist RGB frames and the six ordered standard SO-101 positions. Each inference supplies one absolute position target. The five arm joints use degrees and the gripper uses its native 0–100 scale.

## Prepare the local runtime

1. Finish the course evaluation and export the deployment directory using the course packager. Keep the original model and processor files, the frozen local VLM and tokenizer under `vlm-assets/`, `task-instructions.json`, `handover-contract.json` and its four evidence files together. The package links the weights, training members, camera convention, one-step execution settings and 66 real trials. Read the per-condition results before choosing a policy for the demonstration.
2. Use the matching NERV host revision. Under **Robots → Register SO-101 → Install runtime → SO-101 runtime**, select **SO-101 / LeRobot + SmolVLA** (`lerobot0.6.1-smolvla`). This optional product installs the native provider in its own managed environment. Saving device setup binds the current profile's SO-101 to that interpreter. Use a separate preview profile to keep the original ACT binding. Configure the camera orientation, image format and rate from the contract. In the policy library select **SmolVLA · SO-101**, import the bundle, inspect it, then run its synthetic input check. Keep the checked directory available. [SO-101 setup and import commands](standard-so101.md)
3. Configure the host's `NERV_ASR_PYTHON` to an absolute Python executable with faster-whisper and OpenCC (`OpenCC("t2s")`), and `NERV_ASR_MODEL` to an existing local CTranslate2 Chinese-capable Whisper model directory. The browser needs microphone permission on localhost or HTTPS. The server transcribes each short mono clip on CPU. It returns text to the operator without starting a robot action.

## Run one supervised handover

Open **Operator toolbox → Robot controls** in the connected SO-101 workspace. Obtain manual control, perform the disarmed policy check on the actual camera views, and arm only after verifying the physical setup and stop control.

Choose the registered skill and one of its exact text instructions for a text-only trial. For a voice trial, hold **Hold to speak**, say the item name or full instruction, then release. Read both the recognition result and proposed policy instruction. **Confirm voice instruction** dispatches that choice once. An unfamiliar transcription can be cancelled and recorded again. The button accepts up to ten seconds at a time.

Keep the operator view open. Observe which package moves and when it separates from the gripper. A withdrawn palm before contact is an input to the running policy. Operator stop or takeover instead revokes the current execution and discards late inference. Continue observing through empty-gripper Rest and end the trial. Log the execution ID, actual hand movement, final package location and intervention. A timeout or a stopped execution has an unknown task outcome until the operator checks the evidence.
