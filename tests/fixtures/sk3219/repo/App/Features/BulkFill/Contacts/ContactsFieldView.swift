final class ContactsFieldView {
    var emailText = ""
    var errorLabel: String?

    func emailDidChange(_ text: String) {
        emailText = text
        errorLabel = FieldValidator.validateEmail(text) ? nil : "Invalid email"
    }
}
