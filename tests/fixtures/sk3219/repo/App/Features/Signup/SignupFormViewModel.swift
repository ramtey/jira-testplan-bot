final class SignupFormViewModel {
    var email = ""
    var emailError: String?

    func submit() -> Bool {
        guard email.isValidEmail else {
            emailError = "Enter a valid email address"
            return false
        }
        emailError = nil
        return true
    }
}
