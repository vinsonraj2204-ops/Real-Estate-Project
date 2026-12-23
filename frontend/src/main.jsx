import React from "react";
import ReactDOM from "react-dom/client";
import App from "./App.jsx";
import "./styles.css";
import "./improvements.css";
import "./figma-theme.css";
import "./chat-dashboard.css";

class HavenErrorBoundary extends React.Component {
  constructor(props) {
    super(props);
    this.state = { hasError: false, retryCount: 0 };
  }

  static getDerivedStateFromError() {
    return { hasError: true };
  }

  componentDidCatch(error, info) {
    console.error("Haven UI rendering error.", error, info);
  }

  retry = () => {
    this.setState((state) => ({
      hasError: false,
      retryCount: state.retryCount + 1,
    }));
  };

  render() {
    if (this.state.hasError) {
      return (
        <main className="error-boundary-shell">
          <section className="error-boundary-card">
            <h1>Haven is temporarily unavailable</h1>
            <p>Your conversation is saved in this browser. Retry to restore the existing chat.</p>
            <button type="button" onClick={this.retry}>Try again</button>
          </section>
        </main>
      );
    }
    return <App key={this.state.retryCount} />;
  }
}

ReactDOM.createRoot(document.getElementById("root")).render(
  <React.StrictMode>
    <HavenErrorBoundary />
  </React.StrictMode>,
);
