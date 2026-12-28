# Foreman is installed

It stops a coding agent from rigging its own green check. Once it is enabled, `/foreman` in a chat shows your branch and your pull requests.

**One choice is yours: do you want a second model to review changes too?**

- It catches what fixed rules cannot, such as a test loosened until it passes.
- Each review sends the change's diff to the model you choose and uses its quota.
- A merge never waits for it: turned on, a merge of a change nobody reviewed suggests a review first.

It is off as installed. Hermes may offer to edit Foreman's settings at the end of this installation: there, **Second-model review** is
the first one, and `merge` turns it on. If you skip it, Foreman asks you once, in Hermes, and you can change it whenever you want with
`/foreman auto-review on` or `off`, or in Foreman's settings in Hermes Desktop.
