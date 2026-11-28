final class EditContactFormViewModel {
    var email = ""

    func validate() -> String? {
        if !email.isEmpty && !email.isValidEmail {
            return "Enter a valid email address"
        }
        return nil
    }
}
